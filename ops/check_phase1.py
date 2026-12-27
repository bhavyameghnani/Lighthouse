"""Phase 1 live check: say hello to the local and cloud models."""

from pydantic import BaseModel

from sentinel.config import get_settings, is_placeholder
from sentinel.governance import month_spend
from sentinel.models import get_cloud_llm, get_local_llm


class Greeting(BaseModel):
    greeting: str


settings = get_settings()
print("local:", get_local_llm(settings).invoke("Say hello in five words.").content)
if is_placeholder(settings.models.cloud.model_id):
    print("cloud: NOT TESTED - set BEDROCK_MODEL_ID, AWS_REGION and AWS_PROFILE in .env")
else:
    cloud = get_cloud_llm(settings)
    print("cloud:", cloud.invoke("Say hello in five words.").text)
    structured = cloud.with_structured_output(Greeting, method="json_schema")
    print("cloud structured output:", structured.invoke("Say hello."))
    print(f"spend this month: ${month_spend(settings):.6f}")
