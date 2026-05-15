"""
AI Provider Abstraction Layer for CognitiveAI

Supports multiple LLM backends:
  - GeminiProvider        (default)  — Google Gemini via google-generativeai SDK
  - PerplexityProvider               — Perplexity AI via OpenAI-compatible REST API
  - HuggingFaceProvider              — Local / Hub model via 🤗 Transformers
                                       Default: shashwat417v/cognitive-ai-mental-health-1.5b

The active provider is managed by AIProviderRegistry which is initialised
once at startup and can be switched at runtime via the /ai/provider endpoint.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from abc import ABC, abstractmethod
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------

class AIProviderBase(ABC):
    """Common interface that every LLM provider must implement."""

    name: str = "base"
    display_name: str = "Base Provider"
    default_model: str = ""

    def __init__(self, api_key: str, model: Optional[str] = None):
        self.api_key = api_key
        self.model = model or self.default_model
        self._available: bool = bool(api_key)

    @property
    def is_available(self) -> bool:
        return self._available

    @abstractmethod
    async def generate(
        self,
        messages: List[Dict[str, str]],
        max_tokens: int = 4000,
        temperature: float = 0.7,
    ) -> str:
        """Return the full response string (non-streaming)."""

    @abstractmethod
    async def stream(
        self,
        messages: List[Dict[str, str]],
        max_tokens: int = 4000,
        temperature: float = 0.7,
    ) -> AsyncGenerator[str, None]:
        """Yield response chunks as they arrive."""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "model": self.model,
            "available": self.is_available,
        }


# ---------------------------------------------------------------------------
# Gemini Provider
# ---------------------------------------------------------------------------

class GeminiProvider(AIProviderBase):
    """Google Gemini provider using the google-generativeai SDK."""

    name = "gemini"
    display_name = "Gemini"
    default_model = "gemini-2.5-flash"

    def __init__(self, api_key: str, model: Optional[str] = None):
        super().__init__(api_key, model)
        self._client = None
        if api_key:
            try:
                import google.generativeai as genai  # type: ignore

                genai.configure(api_key=api_key)
                self._genai = genai
                self._client = genai.GenerativeModel(self.model)
                self._available = True
                logger.info(f"GeminiProvider initialised with model={self.model}")
            except ImportError:
                logger.warning(
                    "google-generativeai package not installed. "
                    "Run: pip install google-generativeai"
                )
                self._available = False
            except Exception as exc:
                logger.warning(f"GeminiProvider init failed: {exc}")
                self._available = False
        else:
            logger.info("GEMINI_API_KEY not set — GeminiProvider unavailable")
            self._available = False

    def _convert_messages(self, messages: List[Dict[str, str]]) -> tuple[str, list]:
        """
        Convert OpenAI-style messages to Gemini format.
        Returns (system_instruction, history_parts) where history_parts are
        the non-system turns that can be fed into chat.
        """
        system_parts: List[str] = []
        history: List[Dict[str, Any]] = []

        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role == "system":
                system_parts.append(content)
            elif role == "assistant":
                history.append({"role": "model", "parts": [content]})
            else:
                history.append({"role": "user", "parts": [content]})

        return "\n\n".join(system_parts), history

    async def generate(
        self,
        messages: List[Dict[str, str]],
        max_tokens: int = 4000,
        temperature: float = 0.7,
    ) -> str:
        if not self._available or self._client is None:
            raise RuntimeError("GeminiProvider is not available")

        system_instruction, history = self._convert_messages(messages)

        generation_config = {
            "max_output_tokens": max_tokens,
            "temperature": temperature,
        }

        try:
            # Rebuild model with system instruction if present
            if system_instruction:
                import google.generativeai as genai  # type: ignore

                model = genai.GenerativeModel(
                    self.model,
                    system_instruction=system_instruction,
                    generation_config=generation_config,
                )
            else:
                import google.generativeai as genai  # type: ignore

                model = genai.GenerativeModel(
                    self.model,
                    generation_config=generation_config,
                )

            # Build the prompt from history
            if not history:
                raise ValueError("No user messages provided")

            # For multi-turn, use chat; for single turn, use generate_content
            if len(history) == 1:
                response = await asyncio.to_thread(
                    model.generate_content, history[0]["parts"][0]
                )
            else:
                chat = model.start_chat(history=history[:-1])
                last_user_msg = history[-1]["parts"][0]
                response = await asyncio.to_thread(chat.send_message, last_user_msg)

            return response.text.strip()

        except Exception as exc:
            logger.error(f"GeminiProvider.generate error: {exc}")
            raise

    async def stream(
        self,
        messages: List[Dict[str, str]],
        max_tokens: int = 4000,
        temperature: float = 0.7,
    ) -> AsyncGenerator[str, None]:
        if not self._available or self._client is None:
            yield "Gemini provider is not available."
            return

        system_instruction, history = self._convert_messages(messages)
        generation_config = {
            "max_output_tokens": max_tokens,
            "temperature": temperature,
        }

        try:
            import google.generativeai as genai  # type: ignore

            if system_instruction:
                model = genai.GenerativeModel(
                    self.model,
                    system_instruction=system_instruction,
                    generation_config=generation_config,
                )
            else:
                model = genai.GenerativeModel(
                    self.model, generation_config=generation_config
                )

            if not history:
                yield "No user message provided."
                return

            if len(history) == 1:
                prompt = history[0]["parts"][0]
            else:
                # Build a plain-text multi-turn representation for streaming
                prompt = "\n".join(
                    f"{h['role'].upper()}: {h['parts'][0]}" for h in history
                )

            # Gemini streaming is synchronous; run in thread and yield chunks
            def _stream_sync():
                return model.generate_content(prompt, stream=True)

            response = await asyncio.to_thread(_stream_sync)
            for chunk in response:
                if chunk.text:
                    yield chunk.text

        except Exception as exc:
            logger.error(f"GeminiProvider.stream error: {exc}")
            yield "I'm having trouble generating a response right now. Please try again."


# ---------------------------------------------------------------------------
# Perplexity Provider
# ---------------------------------------------------------------------------

class PerplexityProvider(AIProviderBase):
    """Perplexity AI provider via its OpenAI-compatible REST API."""

    name = "perplexity"
    display_name = "Perplexity"
    default_model = "sonar"

    def __init__(self, api_key: str, model: Optional[str] = None):
        super().__init__(api_key, model)
        self._base_url = "https://api.perplexity.ai/chat/completions"
        if not api_key:
            logger.info("PERPLEXITY_API_KEY not set — PerplexityProvider unavailable")
            self._available = False
        else:
            self._available = True
            logger.info(f"PerplexityProvider initialised with model={self.model}")

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    async def generate(
        self,
        messages: List[Dict[str, str]],
        max_tokens: int = 4000,
        temperature: float = 0.7,
    ) -> str:
        if not self._available:
            raise RuntimeError("PerplexityProvider is not available")

        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }

        max_retries = 2
        attempt = 0
        async with httpx.AsyncClient(timeout=60.0) as client:
            while True:
                attempt += 1
                try:
                    resp = await client.post(
                        self._base_url, headers=self._headers(), json=payload
                    )
                    if resp.status_code == 429:
                        retry_after = resp.headers.get("Retry-After")
                        wait = (
                            int(retry_after)
                            if retry_after and retry_after.isdigit()
                            else 2 ** attempt
                        )
                        if attempt <= max_retries:
                            await asyncio.sleep(wait)
                            continue
                        return "I'm being rate limited. Please try again later."

                    if 500 <= resp.status_code < 600:
                        if attempt <= max_retries:
                            await asyncio.sleep(1 + attempt)
                            continue
                        return "I'm having trouble contacting the knowledge service; please try again later."

                    resp.raise_for_status()
                    result = resp.json()
                    return (
                        result.get("choices", [{}])[0]
                        .get("message", {})
                        .get("content", "")
                        .strip()
                    )

                except httpx.RequestError as exc:
                    logger.warning(f"Perplexity request error (attempt {attempt}): {exc}")
                    if attempt <= max_retries:
                        await asyncio.sleep(1 + attempt)
                        continue
                    return "I apologize, but I'm having trouble generating a response right now. Please try again."
                except Exception as exc:
                    logger.error(f"PerplexityProvider.generate error: {exc}")
                    return "I apologize, but I'm having trouble generating a response right now. Please try again."

    async def stream(
        self,
        messages: List[Dict[str, str]],
        max_tokens: int = 4000,
        temperature: float = 0.7,
    ) -> AsyncGenerator[str, None]:
        if not self._available:
            yield "Perplexity provider is not available."
            return

        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
        }

        max_retries = 2
        attempt = 0
        async with httpx.AsyncClient(timeout=60.0) as client:
            while True:
                attempt += 1
                try:
                    async with client.stream(
                        "POST", self._base_url, headers=self._headers(), json=payload
                    ) as resp:
                        if resp.status_code == 429:
                            retry_after = resp.headers.get("Retry-After")
                            wait = (
                                int(retry_after)
                                if retry_after and retry_after.isdigit()
                                else 2 ** attempt
                            )
                            if attempt <= max_retries:
                                await asyncio.sleep(wait)
                                continue
                            yield "I'm being rate limited. Please try again later."
                            return

                        if 500 <= resp.status_code < 600:
                            if attempt <= max_retries:
                                await asyncio.sleep(1 + attempt)
                                continue
                            yield "I'm having trouble contacting the knowledge service; please try again later."
                            return

                        resp.raise_for_status()
                        async for line in resp.aiter_lines():
                            if line.startswith("data: "):
                                data = line[6:]
                                if data.strip() == "[DONE]":
                                    return
                                try:
                                    chunk = json.loads(data)
                                    delta = chunk.get("choices", [{}])[0].get("delta", {})
                                    content = delta.get("content", "")
                                    if content:
                                        yield content
                                except json.JSONDecodeError:
                                    continue
                        return

                except httpx.RequestError as exc:
                    logger.warning(
                        f"Perplexity stream request error (attempt {attempt}): {exc}"
                    )
                    if attempt <= max_retries:
                        await asyncio.sleep(1 + attempt)
                        continue
                    yield "I apologize, but I'm having trouble generating a response right now. Please try again."
                    return
                except Exception as exc:
                    logger.error(f"PerplexityProvider.stream error: {exc}")
                    yield "I apologize, but I'm having trouble generating a response right now. Please try again."
                    return


# ---------------------------------------------------------------------------
# HuggingFace Provider
# ---------------------------------------------------------------------------

class HuggingFaceProvider(AIProviderBase):
    """
    Provider that loads a model directly from HuggingFace Hub (or a local path)
    using the 🤗 Transformers library.

    Default model: shashwat417v/cognitive-ai-mental-health-1.5b
    (a Qwen2-1.5B fine-tuned with PEFT/LoRA adapters for mental-health therapy)

    Constructor args
    ----------------
    api_key : str
        HuggingFace Hub token (HF_TOKEN).  Pass an empty string to use only
        publicly accessible repos.
    model : str | None
        Hub repo ID or local path.  Defaults to the fine-tuned mental-health model.
    device : str | None
        'cpu', 'cuda', 'mps', or None for auto-detection.
    load_in_8bit : bool
        Quantise to 8-bit with bitsandbytes (requires CUDA).
    """

    name = "huggingface"
    display_name = "FineTuned Model"
    default_model = "shashwat417v/cognitive-ai-mental-health-1.5b"

    def __init__(
        self,
        api_key: str = "",
        model: Optional[str] = None,
        device: Optional[str] = None,
        load_in_8bit: bool = False,
        name: str = "huggingface",
        display_name: str = "FineTuned Model",
    ):
        self.name = name
        self.display_name = display_name
        # HuggingFace providers don't *require* an API key for public repos,
        # so we treat availability as True regardless and handle auth gracefully.
        super().__init__(api_key or "_public_", model)
        self._hf_token: Optional[str] = api_key if api_key else None
        self._device = device
        self._load_in_8bit = load_in_8bit
        self._pipeline = None
        self._tokenizer = None
        self._available = True  # Deferred loading assumes it can be loaded
        self._model_loaded = False

    def _ensure_model_loaded(self) -> None:
        if self._model_loaded:
            return
        self._load_model()
        self._model_loaded = True

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _load_model(self) -> None:
        """Load tokenizer + model into a text-generation pipeline."""
        try:
            import torch  # type: ignore
            from transformers import AutoModelForCausalLM, AutoTokenizer, pipeline  # type: ignore

            logger.info(
                f"HuggingFaceProvider: loading '{self.model}' … "
                "(this may take a while on first run)"
            )

            # Determine device
            if self._device:
                device_str = self._device
            elif torch.cuda.is_available():
                device_str = "cuda"
            elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                device_str = "mps"
            else:
                device_str = "cpu"

            logger.info(f"HuggingFaceProvider: using device='{device_str}'")

            tokenizer_kwargs: Dict[str, Any] = {"trust_remote_code": True}
            model_kwargs: Dict[str, Any] = {"trust_remote_code": True}

            if self._hf_token:
                tokenizer_kwargs["token"] = self._hf_token
                model_kwargs["token"] = self._hf_token

            if self._load_in_8bit and device_str == "cuda":
                model_kwargs["load_in_8bit"] = True
            else:
                model_kwargs["torch_dtype"] = torch.float16 if device_str in ("cuda", "mps") else torch.float32

            tokenizer = AutoTokenizer.from_pretrained(self.model, **tokenizer_kwargs)
            model_obj = AutoModelForCausalLM.from_pretrained(self.model, **model_kwargs)

            # Build pipeline
            pipe_device: Any = 0 if device_str == "cuda" else (-1 if device_str == "cpu" else device_str)
            self._pipeline = pipeline(
                "text-generation",
                model=model_obj,
                tokenizer=tokenizer,
                device=pipe_device,
                trust_remote_code=True,
            )
            self._tokenizer = tokenizer
            self._available = True
            logger.info(f"HuggingFaceProvider: '{self.model}' loaded successfully on {device_str}")

        except ImportError as exc:
            logger.warning(
                f"HuggingFaceProvider: missing dependency — {exc}. "
                "Run: pip install transformers torch accelerate"
            )
        except Exception as exc:
            logger.warning(f"HuggingFaceProvider: model load failed — {exc}")

    def _build_prompt(self, messages: List[Dict[str, str]]) -> str:
        """
        Convert OpenAI-style message list to a single prompt string.
        Tries the tokenizer's chat template first; falls back to manual formatting.
        """
        if self._tokenizer is not None and hasattr(self._tokenizer, "apply_chat_template"):
            try:
                return self._tokenizer.apply_chat_template(
                    messages, tokenize=False, add_generation_prompt=True
                )
            except Exception:
                pass  # fall through to manual format

        # Manual fallback
        parts: List[str] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role == "system":
                parts.append(f"<|system|>\n{content}<|end|>")
            elif role == "assistant":
                parts.append(f"<|assistant|>\n{content}<|end|>")
            else:
                parts.append(f"<|user|>\n{content}<|end|>")
        parts.append("<|assistant|>")
        return "\n".join(parts)

    def _run_inference(self, prompt: str, max_tokens: int, temperature: float) -> str:
        """Synchronous inference — always call via asyncio.to_thread."""
        output = self._pipeline(
            prompt,
            max_new_tokens=max_tokens,
            temperature=max(temperature, 0.01),  # 0 is invalid for sampling
            do_sample=temperature > 0,
            pad_token_id=self._tokenizer.eos_token_id if self._tokenizer else 0,
            return_full_text=False,  # return only the generated portion
        )
        if output and isinstance(output, list):
            generated = output[0].get("generated_text", "")
            return generated.strip()
        return ""

    # ------------------------------------------------------------------
    # AIProviderBase interface
    # ------------------------------------------------------------------

    async def generate(
        self,
        messages: List[Dict[str, str]],
        max_tokens: int = 512,
        temperature: float = 0.7,
    ) -> str:
        if not self._available:
            raise RuntimeError("HuggingFaceProvider is not available.")
            
        await asyncio.to_thread(self._ensure_model_loaded)
        
        if self._pipeline is None:
            raise RuntimeError(
                "HuggingFaceProvider is not available — model failed to load. "
                "Check logs for details."
            )
        prompt = self._build_prompt(messages)
        try:
            result = await asyncio.to_thread(
                self._run_inference, prompt, max_tokens, temperature
            )
            return result or "I'm unable to generate a response right now."
        except Exception as exc:
            logger.error(f"HuggingFaceProvider.generate error: {exc}")
            raise

    async def stream(
        self,
        messages: List[Dict[str, str]],
        max_tokens: int = 512,
        temperature: float = 0.7,
    ) -> AsyncGenerator[str, None]:
        """
        Pseudo-streaming: runs full inference in a thread, then yields the
        response in word-level chunks so the client still gets a streaming
        experience. True token streaming requires TextIteratorStreamer.
        """
        if not self._available:
            yield "HuggingFace provider is not available."
            return

        try:
            await asyncio.to_thread(self._ensure_model_loaded)
        except Exception as exc:
            logger.error(f"HuggingFaceProvider model load error: {exc}")
            yield "Failed to load the model."
            return

        if self._pipeline is None:
            yield "HuggingFace provider is not available — model failed to load."
            return

        try:
            # Use TextIteratorStreamer for real streaming if transformers >= 4.28
            from transformers import TextIteratorStreamer  # type: ignore
            import threading

            prompt = self._build_prompt(messages)
            streamer = TextIteratorStreamer(
                self._tokenizer, skip_prompt=True, skip_special_tokens=True
            )

            generation_kwargs = dict(
                text_inputs=prompt,
                max_new_tokens=max_tokens,
                temperature=max(temperature, 0.01),
                do_sample=temperature > 0,
                pad_token_id=self._tokenizer.eos_token_id if self._tokenizer else 0,
                streamer=streamer,
            )

            thread = threading.Thread(
                target=lambda: self._pipeline(**generation_kwargs), daemon=True
            )
            thread.start()

            # Yield tokens as they are produced
            for token in streamer:
                if token:
                    yield token

            thread.join()

        except ImportError:
            # Fallback: full inference then word-chunked yield
            try:
                full_response = await self.generate(messages, max_tokens, temperature)
                for word in full_response.split():
                    yield word + " "
                    await asyncio.sleep(0)  # allow event loop to breathe
            except Exception as exc:
                logger.error(f"HuggingFaceProvider.stream fallback error: {exc}")
                yield "I'm having trouble generating a response right now. Please try again."
        except Exception as exc:
            logger.error(f"HuggingFaceProvider.stream error: {exc}")
            yield "I'm having trouble generating a response right now. Please try again."

    def to_dict(self) -> Dict[str, Any]:
        base = super().to_dict()
        base["device"] = self._device or "auto"
        return base


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

class AIProviderRegistry:
    """
    Singleton-style registry that holds all configured providers and tracks
    which one is currently active.

    Usage
    -----
    registry = AIProviderRegistry()
    registry.register(GeminiProvider(api_key="..."))
    registry.register(PerplexityProvider(api_key="..."))
    registry.set_active("gemini")          # or "perplexity"
    provider = registry.active_provider    # returns the active AIProviderBase
    """

    def __init__(self):
        self._providers: Dict[str, AIProviderBase] = {}
        self._active_name: Optional[str] = None

    def register(self, provider: AIProviderBase) -> None:
        """Register a provider. Unavailable providers are still registered."""
        self._providers[provider.name] = provider
        logger.info(
            f"Registered provider '{provider.name}' (available={provider.is_available})"
        )

    def set_active(self, name: str) -> bool:
        """
        Set the active provider by name.
        Returns True on success, False if provider is unknown or unavailable.
        """
        if name not in self._providers:
            logger.warning(f"Provider '{name}' is not registered")
            return False
        provider = self._providers[name]
        if not provider.is_available:
            logger.warning(f"Provider '{name}' is registered but not available (missing API key?)")
            return False
        self._active_name = name
        logger.info(f"Active AI provider switched to: {name}")
        return True

    def auto_select(self, preferred: str = "gemini") -> str:
        """
        Pick the active provider automatically:
        1. Try the preferred provider if available.
        2. Fall back to any other available provider.
        3. Return the chosen provider's name (or raise if none available).
        """
        if preferred in self._providers and self._providers[preferred].is_available:
            self._active_name = preferred
            logger.info(f"Auto-selected preferred provider: {preferred}")
            return preferred

        for name, provider in self._providers.items():
            if provider.is_available:
                self._active_name = name
                logger.info(
                    f"Preferred provider '{preferred}' unavailable. "
                    f"Auto-selected fallback: {name}"
                )
                return name

        raise RuntimeError(
            "No AI provider is available. "
            "Please set GEMINI_API_KEY, PERPLEXITY_API_KEY, or ensure the "
            "HuggingFace model can be loaded (transformers + torch required)."
        )

    @property
    def active_provider(self) -> AIProviderBase:
        """Return the currently active provider."""
        if self._active_name is None or self._active_name not in self._providers:
            raise RuntimeError("No active AI provider configured")
        return self._providers[self._active_name]

    @property
    def active_name(self) -> Optional[str]:
        return self._active_name

    def list_providers(self) -> List[Dict[str, Any]]:
        """Return info dict for every registered provider."""
        return [p.to_dict() for p in self._providers.values()]

    def get_provider(self, name: str) -> Optional[AIProviderBase]:
        return self._providers.get(name)


# ---------------------------------------------------------------------------
# Module-level registry instance (shared across the app)
# ---------------------------------------------------------------------------

_registry: Optional[AIProviderRegistry] = None


def get_registry() -> AIProviderRegistry:
    global _registry
    if _registry is None:
        _registry = AIProviderRegistry()
    return _registry


def init_providers(
    gemini_api_key: str = "",
    perplexity_api_key: str = "",
    hf_token: str = "",
    preferred: str = "gemini",
    gemini_model: Optional[str] = None,
    perplexity_model: Optional[str] = None,
    hf_model: Optional[str] = None,
    hf_device: Optional[str] = None,
    hf_load_in_8bit: bool = False,
    load_hf: bool = False,
) -> AIProviderRegistry:
    """
    Convenience function called once at startup.
    Registers all configured providers and auto-selects the active one.

    Parameters
    ----------
    gemini_api_key : str
        Google Gemini API key (GEMINI_API_KEY env var).
    perplexity_api_key : str
        Perplexity AI API key (PERPLEXITY_API_KEY env var).
    hf_token : str
        HuggingFace Hub token for private repos (HF_TOKEN env var).
        Leave empty for public repos.
    preferred : str
        Name of the provider to activate first ('gemini', 'perplexity',
        or 'huggingface').
    gemini_model : str | None
        Override the default Gemini model.
    perplexity_model : str | None
        Override the default Perplexity model.
    hf_model : str | None
        Override the default HuggingFace model repo / local path.
        Defaults to 'shashwat417v/cognitive-ai-mental-health-1.5b'.
    hf_device : str | None
        Device for the HuggingFace model ('cpu', 'cuda', 'mps', or None for auto).
    hf_load_in_8bit : bool
        Enable 8-bit quantisation via bitsandbytes (CUDA only).
    load_hf : bool
        Whether to load the HuggingFace provider at startup.
        Set to True when AI_PROVIDER=huggingface or HF_ENABLED=true.
        Loading is deferred by default because it downloads a multi-GB model.
    """
    global _registry
    _registry = AIProviderRegistry()

    gemini = GeminiProvider(api_key=gemini_api_key, model=gemini_model)
    perplexity = PerplexityProvider(api_key=perplexity_api_key, model=perplexity_model)

    _registry.register(gemini)
    _registry.register(perplexity)

    # Always register all 4 HuggingFace finetuned providers.
    # They use lazy loading — no model weights are downloaded at registration time;
    # the model is only fetched on the first inference call for that provider.
    # This ensures the frontend can always select any finetuned model without
    # needing HF_ENABLED=true or AI_PROVIDER=huggingface in the environment.
    hf1 = HuggingFaceProvider(
        api_key=hf_token,
        model=hf_model or "shashwat417v/cognitive-ai-mental-health-1.5b",
        device=hf_device,
        load_in_8bit=hf_load_in_8bit,
        name="huggingface",
        display_name="FineTuned 1.5B",
    )
    _registry.register(hf1)

    hf2 = HuggingFaceProvider(
        api_key=hf_token,
        model="SpaceXerror/cognitive-ai-mental-health-7b",
        device=hf_device,
        load_in_8bit=hf_load_in_8bit,
        name="huggingface_7b",
        display_name="FineTuned 7B",
    )
    _registry.register(hf2)

    hf3 = HuggingFaceProvider(
        api_key=hf_token,
        model="lilpekka/mental-health-qlora",
        device=hf_device,
        load_in_8bit=hf_load_in_8bit,
        name="huggingface_qlora",
        display_name="FineTuned QLoRA",
    )
    _registry.register(hf3)

    hf4 = HuggingFaceProvider(
        api_key=hf_token,
        model="DemonicCat/cognitiveai-llama-mental-health",
        device=hf_device,
        load_in_8bit=hf_load_in_8bit,
        name="huggingface_llama",
        display_name="FineTuned Llama",
    )
    _registry.register(hf4)

    # If load_hf is explicitly requested, eagerly trigger model load for the primary HF model
    if load_hf and preferred.startswith("huggingface"):
        logger.info("HF_ENABLED=true and preferred is huggingface — model will load on first request")

    _registry.auto_select(preferred)

    return _registry
