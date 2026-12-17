"""FastAPI application for shopping assistant chatbot."""
import json
import uuid
import os
from typing import Dict, Any, Optional
from fastapi import FastAPI, HTTPException, Depends

from .config import settings
from .models import (
    ChatRequest,
    ChatResponse,
    SessionResponse,
    NewSessionRequest,
    NewSessionResponse,
    PactResumeResponse,
)
from .auth.dependencies import get_current_user, get_current_user_optional
from .webhooks import auth_router
from .pact.routes import router as pact_router
from .ucp.client import UCPClient, UCPError
from .nlu.bedrock_client import NLUClient
from .services.catalog_service import CatalogService
from .services.checkout_service import CheckoutService
from .services.payment_service import PaymentService, PointsRequest
from .services.buyer_input import dollars_to_cents, points_question_answered
from .services.checkout_payment import (
    ASK as CARD_ASK,
    build_receipt,
    resolve_card_choice,
    saved_cards_from,
)
from .services.checkout_details import (
    CONFIRM,
    READY,
    STAGE_CARD,
    STAGE_DETAILS,
    STAGE_POINTS,
    points_offer,
    resolve_checkout_details,
    should_force_complete_order,
)
from .services.buyer_claims import buyer_profile_from_token
from .services.merchant_connect import (
    CONNECT_PROMPT,
    merchant_token_usable,
    should_offer_connect,
)
from .services.pact_orders import GENERIC_ERROR, ORDERS_SHOWN, get_pact_orders
from .utils.logger import setup_logger

logger = setup_logger(__name__, settings.log_level)

# Check if running locally (no Lambda environment)
IS_LOCAL = os.environ.get("AWS_EXECUTION_ENV") is None

# Initialize FastAPI app
app = FastAPI(
    title="Shopping Assistant Chatbot",
    description="UCP-compliant shopping assistant with Bedrock NLU",
    version="0.1.0",
)

# CORS is handled by Lambda Function URL configuration in template.yaml
# No need for FastAPI CORS middleware to avoid duplicate headers

# Initialize clients and services
ucp_client = UCPClient()
nlu_client = NLUClient()

# Use in-memory session manager for local development
if IS_LOCAL:
    from .conversation.local_manager import LocalConversationManager
    conversation_manager = LocalConversationManager()
    logger.info("Using LocalConversationManager (in-memory) for local development")
else:
    from .conversation.manager import ConversationManager
    conversation_manager = ConversationManager()
    logger.info("Using ConversationManager (DynamoDB) for AWS Lambda")

catalog_service = CatalogService(ucp_client)
checkout_service = CheckoutService(ucp_client)
payment_service = PaymentService(ucp_client)

# Include webhook routers
app.include_router(auth_router)
app.include_router(pact_router)


def begin_merchant_authorization(state, session_id: str) -> str:
    """
    Start a merchant OAuth (PKCE) flow for this session and return the URL.

    The verifier and state are parked on the session for the callback.
    """
    from .auth.merchant_oauth import merchant_oauth_client

    code_verifier, code_challenge = merchant_oauth_client.generate_pkce_pair()
    intent = "create"
    oauth_state = merchant_oauth_client.generate_state(session_id, intent)
    if not state.merchant_auth:
        state.merchant_auth = {}
    state.merchant_auth["pending_code_verifier"] = code_verifier
    state.merchant_auth["pending_state"] = oauth_state
    conversation_manager.update_session(state)
    return merchant_oauth_client.build_authorization_url(
        state=oauth_state, code_challenge=code_challenge, intent=intent
    )


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy"}


@app.get("/agent-profile")
async def get_agent_profile():
    """Return UCP agent profile for this chatbot."""
    return {
        "id": "shopping-assistant-chatbot",
        "name": "Shopping Assistant",
        "version": "2026-01-11",
        "capabilities": {
            "shopping": {
                "version": "2026-01-11",
                "webhook_url": None  # No webhooks needed for chatbot
            }
        }
    }


@app.get("/discovery")
async def get_discovery():
    """Return UCP discovery document."""
    try:
        discovery = await ucp_client.discover()
        return discovery
    except Exception as e:
        logger.error(f"Discovery failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/session/new", response_model=NewSessionResponse)
async def create_new_session(
    request: NewSessionRequest,
    user: Dict = Depends(get_current_user)
):
    """Create a new conversation session."""
    # Use email from JWT as user_id
    user_id = user["email"]
    session_id = str(uuid.uuid4())
    conversation_manager.create_session(user_id, session_id)
    return NewSessionResponse(session_id=session_id, user_id=user_id)


@app.get("/session/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: str,
    user: Dict = Depends(get_current_user)
):
    """Retrieve session information."""
    user_id = user["email"]
    state = conversation_manager.get_session(user_id, session_id)
    if not state:
        raise HTTPException(status_code=404, detail="Session not found")

    # Verify session belongs to user
    if state.user_id != user_id:
        raise HTTPException(status_code=403, detail="Session does not belong to user")

    return SessionResponse(
        user_id=state.user_id,
        session_id=state.session_id,
        status=state.status,
        checkout_id=state.checkout_id,
        line_items=state.line_items,
        created_at=state.created_at,
        updated_at=state.updated_at,
    )


get_optional_current_user = get_current_user_optional


@app.post("/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    user: Optional[Dict] = Depends(get_optional_current_user)
):
    """
    Main chat endpoint.

    Processes user messages, calls Bedrock for NLU, executes tool calls,
    and returns assistant response with results.

    Supports both anonymous and authenticated users:
    - Anonymous users can search products
    - Authenticated users can add to cart and complete orders
    """

    try:
        # Use email from JWT as user_id, or "anonymous" for non-authenticated
        user_id = user["email"] if user else f"anonymous_{request.session_id}"

        # Get or create session
        state = conversation_manager.get_or_create_session(
            user_id, request.session_id
        )

        # Verify session belongs to user (skip for anonymous)
        if user and state.user_id != user_id:
            raise HTTPException(status_code=403, detail="Session does not belong to user")

        # Add user message to history
        state.add_message("user", request.message)

        # Format messages for the NLU model
        messages = nlu_client.format_messages(
            [{"role": m.role, "content": m.content} for m in state.messages]
        )

        # Initialize result tracking
        results = []
        checkout_summary = None
        order = None
        merchant_auth_required = False
        merchant_auth_url = None
        merchant_error: Optional[str] = None
        forced_reply: Optional[str] = None  # shown verbatim; ends the tool loop
        order_completed = False
        merchant_auth_prompt: Optional[str] = None
        pact_auth_url: Optional[str] = None
        # What goes into chat history in place of text that came from the merchant's agent.
        # The model reads history on later turns, so the merchant's words must not be in it.
        history_text: Optional[str] = None
        pact = get_pact_orders()
        pact_on = bool(user) and pact.enabled

        # Multi-turn tool calling loop (max 3 turns to prevent infinite loops)
        max_iterations = 3
        iteration = 0
        assistant_message = ""

        while iteration < max_iterations:
            iteration += 1
            logger.info(f"Tool calling iteration {iteration}")

            # Call the model. On the first call the checkout tool is forced when the
            # shopper asked to check out or is answering a question we asked.
            force = (
                "complete_order"
                if iteration == 1
                and user
                and should_force_complete_order(
                    request.message, bool(state.checkout_id), state.checkout_stage
                )
                else None
            )
            if force:
                logger.info(f"Forcing {force} (stage={state.checkout_stage})")
            nlu_response = await nlu_client.chat(messages, force_tool=force, check_orders=pact_on)
            assistant_message = nlu_response.get("message", "")

            # If no tool calls, we're done
            if not nlu_response.get("tool_calls"):
                logger.info("No tool calls, ending loop")
                break

            # Add assistant message with tool calls to messages
            messages.append({
                "role": "assistant",
                "content": assistant_message or None,
                "tool_calls": nlu_response.get("tool_calls")
            })

            # Process each tool call
            for tool_call in nlu_response["tool_calls"]:
                tool_name = tool_call["name"]
                tool_id = tool_call["id"]
                arguments = json.loads(tool_call["arguments"])

                # Buyer name, email and address are personal data: keep them out of the logs
                logged_args = {
                    k: ("<redacted>" if k.startswith(("buyer_", "shipping_")) else v)
                    for k, v in arguments.items()
                }
                logger.info(f"Executing tool: {tool_name} with args: {logged_args}")

                tool_result = ""
                try:
                    if tool_name == "search_products":
                        products = await catalog_service.search_products(
                            arguments["query"]
                        )
                        results.extend(products)

                        # Build tool result with product IDs
                        if products:
                            product_list = ", ".join([f"{p['id']}" for p in products[:5]])
                            tool_result = f"Found {len(products)} products. Product IDs: {product_list}"
                        else:
                            tool_result = "No products found"

                        # First product list of the session: invite the shopper to
                        # connect their merchant account before they start a cart.
                        from .auth.merchant_oauth import merchant_oauth_client

                        if should_offer_connect(
                            signed_in=bool(user),
                            found_products=bool(products),
                            token_usable=merchant_token_usable(
                                state.merchant_auth, merchant_oauth_client.is_token_expired
                            ),
                            already_offered=state.connect_offered,
                        ):
                            merchant_auth_url = begin_merchant_authorization(state, request.session_id)
                            merchant_auth_required = True
                            merchant_auth_prompt = CONNECT_PROMPT
                            state.connect_offered = True

                    elif tool_name == "add_to_cart":
                        # Require authentication for cart operations
                        if not user:
                            tool_result = "ERROR: You must login to add items to cart. Please login to continue."
                            logger.info("Anonymous user attempted to add to cart")
                        else:
                            # Check if user has merchant authorization
                            merchant_auth = state.merchant_auth
                            if not merchant_auth or not merchant_auth.get("access_token"):
                                # Generate authorization URL with PKCE and intent
                                from .auth.merchant_oauth import merchant_oauth_client

                                code_verifier, code_challenge = merchant_oauth_client.generate_pkce_pair()
                                intent = "create"
                                oauth_state = merchant_oauth_client.generate_state(request.session_id, intent)

                                # Store code_verifier in session for later callback
                                if not state.merchant_auth:
                                    state.merchant_auth = {}
                                state.merchant_auth["pending_code_verifier"] = code_verifier
                                state.merchant_auth["pending_state"] = oauth_state
                                conversation_manager.update_session(state)

                                merchant_auth_url = merchant_oauth_client.build_authorization_url(
                                    state=oauth_state,
                                    code_challenge=code_challenge,
                                    intent=intent
                                )

                                tool_result = f"To add items to your cart, please authorize access to the merchant."
                                merchant_auth_required = True
                                logger.info(f"User {user_id} needs merchant authorization for cart operations")
                            else:
                                # Check if token is expired
                                from .auth.merchant_oauth import merchant_oauth_client
                                expires_at = merchant_auth.get("expires_at")
                                if expires_at and merchant_oauth_client.is_token_expired(expires_at):
                                    # Try to refresh
                                    refresh_token = merchant_auth.get("refresh_token")
                                    if refresh_token:
                                        try:
                                            token_response = await merchant_oauth_client.refresh_access_token(refresh_token)
                                            state.merchant_auth = {
                                                "access_token": token_response["access_token"],
                                                "refresh_token": token_response.get("refresh_token", refresh_token),
                                                "expires_at": merchant_oauth_client.calculate_expiration(token_response["expires_in"]),
                                                "merchant_user": merchant_auth.get("merchant_user"),
                                            }
                                            conversation_manager.update_session(state)
                                        except Exception as e:
                                            logger.error(f"Token refresh failed: {e}")

                                            # Generate new authorization URL
                                            code_verifier, code_challenge = merchant_oauth_client.generate_pkce_pair()
                                            intent = "create"
                                            oauth_state = merchant_oauth_client.generate_state(request.session_id, intent)

                                            state.merchant_auth["pending_code_verifier"] = code_verifier
                                            state.merchant_auth["pending_state"] = oauth_state
                                            conversation_manager.update_session(state)

                                            merchant_auth_url = merchant_oauth_client.build_authorization_url(
                                                state=oauth_state,
                                                code_challenge=code_challenge,
                                                intent=intent
                                            )

                                            tool_result = "Your merchant authorization has expired. Please re-authorize access to the merchant."
                                            merchant_auth_required = True
                                            continue

                                product_id = arguments["product_id"]
                                quantity = arguments.get("quantity", 1)
                                product_info = await catalog_service.get_product_by_id(product_id)

                                # Pass merchant token to checkout service
                                merchant_token = state.merchant_auth.get("access_token")
                                checkout_response = await checkout_service.add_item(
                                    state, product_id, quantity, product_info, merchant_token
                                )
                                checkout_summary = await checkout_service.get_checkout_summary(
                                    state, merchant_token
                                )
                                product_name = (product_info or {}).get('name', product_id)
                                tool_result = f"Added {quantity} x {product_name} to cart"

                    elif tool_name == "update_cart_quantity":
                        if not user:
                            tool_result = "ERROR: You must login to manage cart. Please login to continue."
                        else:
                            product_id = arguments["product_id"]
                            quantity = arguments["quantity"]

                            merchant_token = (state.merchant_auth or {}).get("access_token")
                            checkout_response = await checkout_service.update_item_quantity(
                                state, product_id, quantity, merchant_token
                            )
                            checkout_summary = await checkout_service.get_checkout_summary(
                                state, merchant_token
                            )
                            if quantity == 0:
                                tool_result = f"Removed {product_id} from cart"
                            else:
                                tool_result = f"Updated {product_id} quantity to {quantity}"

                    elif tool_name == "remove_from_cart":
                        if not user:
                            tool_result = "ERROR: You must login to manage cart. Please login to continue."
                        else:
                            product_id = arguments["product_id"]

                            merchant_token = (state.merchant_auth or {}).get("access_token")
                            checkout_response = await checkout_service.remove_item(
                                state, product_id, merchant_token
                            )
                            checkout_summary = await checkout_service.get_checkout_summary(
                                state, merchant_token
                            )
                            tool_result = f"Removed {product_id} from cart"

                    elif tool_name == "view_cart":
                        if not user:
                            tool_result = "ERROR: You must login to view cart. Please login to continue."
                        else:
                            cart = await checkout_service.get_cart(
                                state, (state.merchant_auth or {}).get("access_token")
                            )
                            if cart:
                                # Count total quantity across all line items
                                line_items = cart.get("line_items", [])
                                total_quantity = sum(item.get("quantity", 1) for item in line_items)
                                line_item_count = len(line_items)

                                if line_item_count == 1:
                                    tool_result = f"Cart has {total_quantity} item(s)"
                                else:
                                    tool_result = f"Cart has {total_quantity} item(s) across {line_item_count} products"

                                checkout_summary = cart
                            else:
                                tool_result = "Cart is empty"

                    elif tool_name == "apply_discount_code":
                        if not user:
                            tool_result = "ERROR: You must login to apply discounts. Please login to continue."
                        else:
                            # Check if user has merchant authorization
                            merchant_auth = state.merchant_auth
                            if not merchant_auth or not merchant_auth.get("access_token"):
                                # Same merchant auth flow as add_to_cart
                                from .auth.merchant_oauth import merchant_oauth_client

                                code_verifier, code_challenge = merchant_oauth_client.generate_pkce_pair()
                                intent = "create"
                                oauth_state = merchant_oauth_client.generate_state(request.session_id, intent)

                                if not state.merchant_auth:
                                    state.merchant_auth = {}
                                state.merchant_auth["pending_code_verifier"] = code_verifier
                                state.merchant_auth["pending_state"] = oauth_state
                                conversation_manager.update_session(state)

                                merchant_auth_url = merchant_oauth_client.build_authorization_url(
                                    state=oauth_state,
                                    code_challenge=code_challenge,
                                    intent=intent
                                )

                                tool_result = f"To apply discount codes, please authorize access to the merchant."
                                merchant_auth_required = True
                                logger.info(f"User {user_id} needs merchant authorization for discount operations")
                            else:
                                # Pass merchant token to apply discount
                                merchant_token = state.merchant_auth.get("access_token")
                                code = arguments["code"]
                                checkout_response = await checkout_service.apply_discount(
                                    state, code, merchant_token
                                )
                                checkout_summary = await checkout_service.get_checkout_summary(
                                    state, merchant_token
                                )
                                tool_result = f"Applied discount code: {code}"

                    elif tool_name == "check_orders":
                        if not pact_on:
                            tool_result = "ERROR: Order lookup needs a signed-in shopper." if not user else "ERROR: Order lookup is not available."
                        else:
                            asked = await pact.ask(state, user["sub"], str(arguments.get("question") or request.message))
                            if asked.kind == "reply":
                                # The merchant's words go to the shopper; the model only learns that it happened.
                                forced_reply = asked.text
                                history_text = ORDERS_SHOWN
                                tool_result = ORDERS_SHOWN
                            elif asked.kind == "step_up":
                                pact_auth_url = asked.auth_url
                                forced_reply = asked.text  # our own wording, not the merchant's
                                tool_result = "Waiting for the shopper to approve access at the merchant."
                            else:
                                forced_reply = asked.text or GENERIC_ERROR
                                tool_result = "The order lookup did not complete."

                    elif tool_name == "complete_order":
                        if not user:
                            tool_result = "ERROR: You must login to complete orders. Please login to continue."
                        else:
                            merchant_token = (state.merchant_auth or {}).get("access_token")
                            token_profile = buyer_profile_from_token(
                                merchant_token,
                                settings.merchant_claims_namespace,
                                settings.merchant_claim_name,
                                settings.merchant_claim_email,
                                settings.merchant_claim_address,
                            )
                            decision = resolve_checkout_details(
                                state.messages,
                                arguments,
                                token_profile,
                                payment_service._parse_address,
                                since=state.checkout_floor,
                            )
                            if decision.kind == CONFIRM:
                                forced_reply = decision.message
                                state.checkout_stage = STAGE_DETAILS
                                tool_result = "Waiting for the user to confirm their saved details."
                            elif decision.kind != READY:
                                tool_result = decision.message
                            else:
                                buyer_info = decision.buyer_info
                                shipping_address = decision.address
                                logger.info(f"Placing order with {decision.source} details")
                                state.buyer_info = buyer_info
                                use_points = arguments.get("use_points")

                                # Ask about points at every checkout, but only for
                                # shoppers the merchant recognizes as members.
                                checkout_now = await ucp_client.get_checkout(
                                    state.checkout_id, merchant_token
                                )
                                scoped_messages = state.messages[state.checkout_floor:]

                                # 1. Which card? The merchant lists the buyer's saved cards
                                #    on the checkout; the shopper picks one and only its id is sent.
                                cards = saved_cards_from(checkout_now)
                                chosen_card = None
                                card_pending = False
                                if cards:
                                    card_decision = resolve_card_choice(scoped_messages, cards)
                                    if card_decision.kind == CARD_ASK:
                                        card_pending = True
                                        forced_reply = card_decision.message
                                        state.checkout_stage = STAGE_CARD
                                        tool_result = "Waiting for the user to choose a saved card."
                                    else:
                                        chosen_card = card_decision.card

                                # 2. Loyalty points: asked at every checkout, but only of
                                #    shoppers the merchant recognizes as members.
                                is_member = bool(checkout_now.get("loyalty"))
                                points = None
                                if card_pending:
                                    pass
                                elif is_member and not points_question_answered(scoped_messages):
                                    profile = await ucp_client.get_profile()
                                    handler = profile.handler_by_id("mock_loyalty_points") or {}
                                    config = handler.get("config") or {}
                                    forced_reply = points_offer(
                                        config.get("max_redeem_percent"),
                                        (config.get("currency") or {}).get("name"),
                                    )
                                    state.checkout_stage = STAGE_POINTS
                                    tool_result = "Waiting for the user to answer the loyalty points question."
                                elif is_member and use_points is None:
                                    tool_result = (
                                        "ERROR: Set use_points to the user's answer: 'no', 'max' "
                                        "or 'amount' (with points_amount_dollars)."
                                    )
                                else:
                                    if is_member and use_points == "max":
                                        points = PointsRequest()
                                    elif is_member and use_points == "amount":
                                        if arguments.get("points_amount_dollars") is None:
                                            raise ValueError(
                                                "How many dollars of points would you like to use?"
                                            )
                                        points = PointsRequest(
                                            dollars_to_cents(arguments["points_amount_dollars"])
                                        )
                                    await checkout_service.setup_fulfillment(
                                        state, shipping_address, merchant_token
                                    )
                                    order_response = await payment_service.complete_checkout(
                                        state, buyer_info, merchant_token, points=points,
                                        address=shipping_address, card=chosen_card,
                                    )
                                    order = order_response.get("order", {})
                                    state.checkout_stage = None

                                    # Write the confirmation from the merchant's own response
                                    handler_cfg = (
                                        (await ucp_client.get_profile()).handler_by_id("mock_loyalty_points") or {}
                                    ).get("config") or {}
                                    forced_reply = build_receipt(
                                        order_response,
                                        buyer_name=buyer_info["buyer_name"],
                                        address_line=", ".join(
                                            p for p in (
                                                shipping_address.get("street_address"),
                                                shipping_address.get("address_locality"),
                                                " ".join(x for x in (shipping_address.get("address_region"),
                                                                     shipping_address.get("postal_code")) if x),
                                            ) if p
                                        ),
                                        card_labels={c.id: c.label() for c in cards} or {"card_1": "Test card"},
                                        cents_per_point=int(handler_cfg.get("cents_per_point") or 1),
                                        points_name=(handler_cfg.get("currency") or {}).get("name"),
                                    )
                                    order_completed = True
                                    tool_result = "Order completed successfully"

                except UCPError as e:
                    # Merchant failures are shown to the shopper as-is, not
                    # paraphrased by the model, and are not retried.
                    logger.error(f"Merchant error in {tool_name}: {e}")
                    if e.needs_reauthorization:
                        # Missing or under-scoped token: send the shopper back
                        # through "Connect Merchant Account" instead of an error.
                        merchant_auth_url = begin_merchant_authorization(state, request.session_id)
                        merchant_auth_required = True
                        merchant_error = (
                            "The merchant needs you to reconnect your account before "
                            "this can go through. Use the Connect Merchant Account button."
                        )
                    else:
                        merchant_error = e.user_message()
                    tool_result = f"Error: {merchant_error}"
                except ValueError as e:
                    logger.error(f"Tool execution error ({tool_name}): {e}")
                    merchant_error = str(e)
                    tool_result = f"Error: {e}"
                except Exception as e:
                    logger.error(f"Tool execution error ({tool_name}): {e}", exc_info=True)
                    tool_result = f"Error: {str(e)}"

                # Add tool result to messages for next model call
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_id,
                    "content": tool_result
                })

            if merchant_error or forced_reply:
                break

        if merchant_error:
            assistant_message = merchant_error
        elif forced_reply:
            assistant_message = forced_reply

        # Add final assistant message to history
        if assistant_message:
            state.add_message("assistant", history_text or assistant_message)

        # The next order in this session starts a fresh set of checkout questions
        if order_completed:
            state.checkout_floor = len(state.messages)

        # Update session in database
        conversation_manager.update_session(state)

        # Get checkout summary if we have an active checkout
        if state.checkout_id and not checkout_summary and not order:
            checkout_summary = await checkout_service.get_checkout_summary(
                state, (state.merchant_auth or {}).get("access_token")
            )

        return ChatResponse(
            text=assistant_message,
            results=results,
            checkout_summary=checkout_summary,
            order=order,
            merchant_auth_required=merchant_auth_required,
            merchant_auth_url=merchant_auth_url,
            merchant_auth_prompt=merchant_auth_prompt,
            pact_auth_required=pact_auth_url is not None,
            pact_auth_url=pact_auth_url,
        )

    except Exception as e:
        logger.error(f"Chat error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/pact/orders/resume", response_model=PactResumeResponse)
async def resume_pact_orders(session_id: str, user: Dict = Depends(get_current_user)):
    """The page polls this while the shopper approves access in the popup (one poll per call)."""
    pact = get_pact_orders()
    state = conversation_manager.get_session(user["email"], session_id)
    if not state:
        raise HTTPException(status_code=404, detail="Session not found")
    if not pact.enabled or not (state.pact or {}).get("pending"):
        return PactResumeResponse(status="none")

    outcome = await pact.resume(state, user["sub"])
    if outcome.kind == "reply":
        state.add_message("assistant", ORDERS_SHOWN)  # history gets the marker, not the merchant's text
    conversation_manager.update_session(state)
    return PactResumeResponse(
        status="reply" if outcome.kind == "reply" else outcome.kind,
        text=outcome.text, interval=outcome.interval, auth_url=outcome.auth_url,
    )


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on shutdown."""
    await ucp_client.close()
