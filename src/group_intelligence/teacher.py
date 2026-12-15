"""Background Groq teacher: learns only from persisted, consented group messages.

Groq is never called from the Telegram reply path. It analyzes batches in the
background, stores group observations, and creates varied examples only from
explicit Telegram reply-to pairs. API failures leave jobs retryable.
"""
from __future__ import annotations

import json
import logging
import os
import random
import time
import urllib.error
import urllib.request
from collections import defaultdict

from .training import sanitize_shared_text

log = logging.getLogger(__name__)


class GroqTeacher:
    def __init__(self, repository, *, api_key: str | None = None,
                 model: str | None = None, poll_seconds: float = 8.0):
        self.repository = repository
        self.api_key = (api_key or os.getenv("GROQ_API_KEY", "")).strip()
        self.model = (model or os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")).strip()
        self.poll_seconds = poll_seconds

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _complete(self, messages: list[dict], *, temperature: float = 0.2) -> dict:
        payload = json.dumps({
            "model": self.model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": messages,
        }).encode("utf-8")
        request = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                # Cloudflare may reject urllib's default Python-urllib/<version>
                # signature with error 1010 before the request reaches Groq.
                "User-Agent": "BubenTelegramBot/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=45) as response:
            body = json.loads(response.read().decode("utf-8"))
        content = body["choices"][0]["message"]["content"]
        return json.loads(content)

    def process_once(self, limit: int = 30) -> int:
        if not self.enabled:
            return 0
        jobs = self.repository.claim_teacher_jobs(limit=limit)
        if not jobs:
            return 0
        log.info("teacher claimed jobs=%s", len(jobs))
        grouped = defaultdict(list)
        for job in jobs:
            grouped[job["group_id"]].append(job)
        completed = 0
        for group_id, batch in grouped.items():
            try:
                # IDs and Telegram names are deliberately not sent to Groq.
                transcript = [
                    {"text": job["reply"], "reply_to": job["prompt"] or None}
                    for job in batch
                ]
                result = self._complete([
                    {"role": "system", "content": (
                        "Ты фоновый аналитик групповой переписки. Верни только JSON: "
                        "{\"observations\":[строки],\"examples\":[{\"prompt\":строка,"
                        "\"reply\":строка,\"variants\":[строка]}]}. "
                        "Изучи сленг, темы, манеру общения и ход разговора по всем сообщениям. В observations также кратко объясняй Бубену, как уместно реагировать на повторяющиеся ситуации и что можно ответить, если появится похожая реплика; отделяй наблюдения от рекомендаций, не выдавай предположения за факты. "
                        "Не выдумывай факты, отношения и контекст. Примеры ответов создавай "
                        "ТОЛЬКО для явно указанной пары reply_to -> text. Сохраняй смысл "
                        "исходного ответа; variants — до 3 разных естественных перефразировок, "
                        "без новых фактов. Не превращай отдельные слова в универсальные ответы. "
                        "Если данных недостаточно, верни пустые массивы."
                    )},
                    {"role": "user", "content": json.dumps(transcript, ensure_ascii=False)},
                ])
                observations = result.get("observations", [])
                clean_observations = (
                    [str(x)[:500] for x in observations[:12]
                     if isinstance(x, str) and x.strip()]
                    if isinstance(observations, list) else []
                )
                if clean_observations:
                    self.repository.save_teacher_observations(
                        group_id, clean_observations, len(batch))
                accepted = []
                for item in result.get("examples", []) if isinstance(result.get("examples", []), list) else []:
                    if not isinstance(item, dict):
                        continue
                    prompt = sanitize_shared_text(str(item.get("prompt") or ""))[:500]
                    reply = sanitize_shared_text(str(item.get("reply") or ""))[:500]
                    # Require exact evidence in this batch, so Groq cannot invent prompts.
                    if not prompt or not reply or not any(
                        prompt == (job["prompt"] or "") and reply == job["reply"] for job in batch
                    ):
                        continue
                    variants = item.get("variants", [])
                    source_job = next((job for job in batch
                                       if prompt == (job["prompt"] or "") and reply == job["reply"]), None)
                    if source_job is None:
                        continue
                    provenance = (source_job["contributor_key"], source_job["prompt_author_key"])
                    accepted.append((prompt, reply, "", *provenance))
                    if isinstance(variants, list):
                        for variant in variants[:3]:
                            value = sanitize_shared_text(str(variant))[:500]
                            if value and value.casefold() != reply.casefold() and len(value) >= 2:
                                accepted.append((prompt, value, "", *provenance))
                saved_examples = (
                    self.repository.add_teacher_learned_replies(group_id, accepted)
                    if accepted else 0
                )
                self.repository.finish_teacher_jobs([job["id"] for job in batch])
                completed += len(batch)
                log.info(
                    "teacher batch completed group=%s jobs=%s observations=%s learned_examples=%s",
                    str(group_id)[:8], len(batch), len(clean_observations), saved_examples,
                )
            except urllib.error.HTTPError as error:
                try:
                    detail = error.read(1000).decode("utf-8", errors="replace")
                except Exception:
                    detail = ""
                # Provider error bodies contain diagnostics, never authorization headers.
                log.warning(
                    "Groq teacher batch failed group=%s jobs=%s status=%s reason=%s body=%s",
                    str(group_id)[:8], len(batch), error.code,
                    str(error.reason)[:160], detail[:700],
                )
                self.repository.fail_teacher_jobs(
                    [job["id"] for job in batch], f"HTTP {error.code}"
                )
            except Exception as error:
                log.warning("Groq teacher batch failed group=%s jobs=%s error=%s",
                            str(group_id)[:8], len(batch), type(error).__name__)
                self.repository.fail_teacher_jobs([job["id"] for job in batch],
                                                  type(error).__name__)
        return completed

    def run_forever(self) -> None:
        if not self.enabled:
            log.info("Groq teacher disabled: GROQ_API_KEY is not set")
            return
        log.info("Groq teacher background worker started; model=%s", self.model)
        while True:
            try:
                count = self.process_once()
                if not count:
                    time.sleep(self.poll_seconds)
            except Exception as error:
                log.exception("Groq teacher worker error: %s", type(error).__name__)
                time.sleep(max(self.poll_seconds, 10))
