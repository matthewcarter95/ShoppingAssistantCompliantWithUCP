"""Pytest configuration and fixtures."""
import pytest
import os

# Set test environment variables
os.environ["DYNAMODB_TABLE"] = "TestConversationSessions"
os.environ["AWS_REGION"] = "us-east-1"
