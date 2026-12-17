"""Amazon Bedrock (Converse API) client for natural language understanding.

Keeps the same interface the app used with OpenAI: messages come in OpenAI-style
(system / user / assistant / tool, with assistant ``tool_calls``) and ``chat`` returns
``{"message": str, "tool_calls": [{"id", "name", "arguments": <json string>}]}``.
"""
import asyncio
import json
from typing import Any, Dict, List, Optional

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from ..config import settings
from ..utils.logger import setup_logger
from .tools import SYSTEM_PROMPT, tools_for

logger = setup_logger(__name__, settings.log_level)


def _to_tool_config(tools: List[Dict[str, Any]], force_tool: Optional[str]) -> Dict[str, Any]:
    """OpenAI function tool definitions -> Converse toolConfig."""
    specs = [
        {
            "toolSpec": {
                "name": t["function"]["name"],
                "description": t["function"].get("description", ""),
                "inputSchema": {"json": t["function"]["parameters"]},
            }
        }
        for t in tools
    ]
    choice: Dict[str, Any] = {"tool": {"name": force_tool}} if force_tool else {"auto": {}}
    return {"tools": specs, "toolChoice": choice}


def _append(converse: List[Dict[str, Any]], role: str, blocks: List[Dict[str, Any]]) -> None:
    """Add blocks to the conversation, merging into the previous turn when the role repeats
    (Converse requires strictly alternating user/assistant turns)."""
    if not blocks:
        return
    if converse and converse[-1]["role"] == role:
        converse[-1]["content"].extend(blocks)
    else:
        converse.append({"role": role, "content": list(blocks)})


def to_converse_messages(messages: List[Dict[str, Any]]) -> tuple:
    """OpenAI-style messages -> (system blocks, Converse messages)."""
    system: List[Dict[str, Any]] = []
    converse: List[Dict[str, Any]] = []

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")

        if role == "system":
            if content:
                system.append({"text": content})
        elif role == "assistant":
            blocks: List[Dict[str, Any]] = []
            if content:
                blocks.append({"text": content})
            for tc in msg.get("tool_calls") or []:
                try:
                    tool_input = json.loads(tc["arguments"]) if tc.get("arguments") else {}
                except (TypeError, ValueError):
                    tool_input = {}
                blocks.append({"toolUse": {"toolUseId": tc["id"], "name": tc["name"], "input": tool_input}})
            _append(converse, "assistant", blocks)
        elif role == "tool":
            # Tool results go back as a user turn; several results in a row share one turn.
            _append(converse, "user", [{
                "toolResult": {
                    "toolUseId": msg["tool_call_id"],
                    "content": [{"text": msg.get("content") or "(no output)"}],
                }
            }])
        elif role == "user":
            if content:
                _append(converse, "user", [{"text": content}])

    return system, converse


class NLUClient:
    """Client for Bedrock Converse with tool use."""

    def __init__(self, model: Optional[str] = None, region: Optional[str] = None):
        self.model = model or settings.chatbot_model
        self._force_unsupported = False
        self.client = boto3.client(
            "bedrock-runtime",
            region_name=region or settings.aws_region,
            config=Config(read_timeout=25, retries={"max_attempts": 2, "mode": "standard"}),
        )

    async def chat(
        self, messages: List[Dict[str, Any]], force_tool: Optional[str] = None, check_orders: bool = False
    ) -> Dict[str, Any]:
        """
        Send a Converse request with tools.

        Args:
            messages: Conversation history in OpenAI format (may include tool_calls and tool results)
            force_tool: If set, the model must call this tool (arguments still come from the model)
            check_orders: Offer the check_orders tool (merchant agent configured)

        Returns:
            {'message': assistant text, 'tool_calls': [{'id', 'name', 'arguments'}]}
        """
        if not messages or messages[0].get("role") != "system":
            messages = [{"role": "system", "content": SYSTEM_PROMPT}] + messages

        system, converse = to_converse_messages(messages)
        tools = tools_for(check_orders)

        async def call(forced: Optional[str]) -> Dict[str, Any]:
            # Some models (e.g. Sonnet 5.x) reject toolChoice "tool"; there the instruction
            # below stands in for it.
            sys_blocks = system + (
                [{"text": f"The shopper's message requires you to call the {forced} function now."}]
                if forced and self._force_unsupported
                else []
            )
            return await asyncio.to_thread(
                self.client.converse,
                modelId=self.model,
                system=sys_blocks,
                messages=converse,
                toolConfig=_to_tool_config(tools, None if self._force_unsupported else forced),
            )

        try:
            try:
                response = await call(force_tool)
            except ClientError as e:
                if force_tool and not self._force_unsupported and "tool_choice" in str(e):
                    logger.warning(f"{self.model} does not support forced tool choice; using an instruction instead")
                    self._force_unsupported = True
                    response = await call(force_tool)
                else:
                    raise
        except Exception as e:
            logger.error(f"Bedrock API error: {e}")
            raise

        result: Dict[str, Any] = {"message": "", "tool_calls": []}
        for block in response["output"]["message"]["content"]:
            if "text" in block:
                result["message"] += block["text"]
            elif "toolUse" in block:
                tu = block["toolUse"]
                result["tool_calls"].append({
                    "id": tu["toolUseId"],
                    "name": tu["name"],
                    "arguments": json.dumps(tu.get("input") or {}),
                })

        if result["tool_calls"]:
            logger.info(f"Bedrock returned {len(result['tool_calls'])} tool calls")
        return result

    def format_messages(
        self, conversation_history: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Prefix the system prompt and keep only user/assistant turns."""
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        for msg in conversation_history:
            if msg.get("role") in ["user", "assistant"]:
                messages.append({"role": msg["role"], "content": msg.get("content", "")})
        return messages
