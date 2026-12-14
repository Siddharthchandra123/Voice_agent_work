import json
import httpx

from app.config import settings


class LLM:

    @property
    def provider(self):
        return settings.llm_provider.lower()

    async def chat(self, messages, tools=None):

        if self.provider == "ollama":

            payload = {
                "model": settings.ollama_model,
                "messages": messages,
                "stream": False,
                "options": {
                    "temperature": 0.2
                }
            }

            if tools:
                payload["tools"] = tools

            url = (
                settings.ollama_base_url.rstrip("/")
                + "/api/chat"
            )

            async with httpx.AsyncClient(
                timeout=settings.llm_timeout_seconds
            ) as client:

                response = await client.post(url, json=payload)
                response.raise_for_status()

                data = response.json()
                message = data.get("message")

                if not isinstance(message, dict):
                    raise RuntimeError("Invalid Ollama response.")

                return message

        if self.provider == "vllm":

            payload = {
                "model": settings.vllm_model,
                "messages": messages,
                "stream": False,
                "temperature": 0.2
            }

            if tools:
                payload["tools"] = tools

            url = (
                settings.vllm_base_url.rstrip("/")
                + "/chat/completions"
            )

            async with httpx.AsyncClient(
                timeout=settings.llm_timeout_seconds
            ) as client:

                response = await client.post(url, json=payload)
                response.raise_for_status()

                data = response.json()

                return data["choices"][0]["message"]

        raise ValueError(
            f"Unsupported LLM provider: {self.provider}"
        )

    async def stream(self, messages):

        if self.provider == "ollama":

            payload = {
                "model": settings.ollama_model,
                "messages": messages,
                "stream": True,
                "options": {
                    "temperature": 0.3
                }
            }

            url = (
                settings.ollama_base_url.rstrip("/")
                + "/api/chat"
            )

            async with httpx.AsyncClient(
                timeout=settings.llm_timeout_seconds
            ) as client:

                async with client.stream(
                    "POST", url, json=payload
                ) as response:

                    response.raise_for_status()

                    async for line in response.aiter_lines():

                        if not line:
                            continue

                        data = json.loads(line)

                        token = data.get(
                            "message", {}
                        ).get("content", "")

                        if token:
                            yield token

                        if data.get("done"):
                            break

        elif self.provider == "vllm":

            payload = {
                "model": settings.vllm_model,
                "messages": messages,
                "stream": True,
                "temperature": 0.3
            }

            url = (
                settings.vllm_base_url.rstrip("/")
                + "/chat/completions"
            )

            async with httpx.AsyncClient(
                timeout=settings.llm_timeout_seconds
            ) as client:

                async with client.stream(
                    "POST", url, json=payload
                ) as response:

                    response.raise_for_status()

                    async for line in response.aiter_lines():

                        if not line.startswith("data:"):
                            continue

                        data = line[5:].strip()

                        if data == "[DONE]":
                            break

                        try:
                            token = json.loads(data)[
                                "choices"
                            ][0]["delta"].get("content", "")

                            if token:
                                yield token

                        except (KeyError, IndexError, ValueError):
                            continue

        else:
            raise ValueError(
                f"Unsupported LLM provider: {self.provider}"
            )


llm = LLM()
