from pydantic_ai import models

# Tests use scripted models. A test that reaches Claude by mistake fails instead of spending money.
models.ALLOW_MODEL_REQUESTS = False
