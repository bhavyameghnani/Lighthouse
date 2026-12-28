"""Market scout: a managed agent that sees public news only and knows nothing about the owner."""

import os

from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_aws import ChatBedrockConverse
from managed_deepagents import define_deep_agent

from middleware.limits import Limits
from tools.news import list_headlines, read_article, save_finding

agent = define_deep_agent(
    name="lighthouse-scout",
    model=ChatBedrockConverse(
        model=os.environ["BEDROCK_MODEL_ID"],
        region_name=os.environ["AWS_REGION"],
        max_tokens=3000,
        reasoning_effort="low",
    ),
    tools=[list_headlines, read_article, save_finding],
    middleware=[Limits(), ModelCallLimitMiddleware(run_limit=30, exit_behavior="end")],
)
