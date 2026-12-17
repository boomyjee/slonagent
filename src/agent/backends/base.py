"""BaseBackend — контракт бэкенда LLM-вызовов для Agent.

Backend хранит provider-specific state (клиент, сессия, MCP-сервер) и
делает LLM-вызов через свой API. Agent делегирует ему `llm()` и `close()`.
"""


class BaseBackend:
    def __init__(self, agent):
        self.agent = agent
        self._cached_tokens_before: int | None = None  # сколько взято из кэша в прошлом запросе

    async def _build_system_prompt(self, user_text: str, system_prompt: str | None, *, notify: bool = True) -> str:
        parts = await self._build_system_prompt_parts(user_text, system_prompt, notify=notify)
        return "\n\n".join(parts)

    async def _build_system_prompt_parts(self, user_text: str, system_prompt: str | None, *, notify: bool = True) -> list[str]:
        parts = []
        for skill in sorted(self.agent.skills, key=lambda s: s.get_context_prompt_priority(), reverse=True):
            context = await skill.get_context_prompt(user_text)
            if context:
                parts.append(context)
                if notify:
                    await self.agent.transport.send_system_prompt(f"[{type(skill).__name__}]\n{context}")
        if system_prompt:
            parts.append(system_prompt)
        return parts

    async def report_cache(self, cached_tokens: int, input_tokens: int):
        """Пишет в чат, когда кэш сбросился. cached_tokens — сколько входных токенов запроса взято
        из кэша, input_tokens — сколько их всего.

        Пока история только растёт, из кэша берётся не меньше, чем в прошлый раз. Меньше — значит
        начало запроса изменилось (сжатие памяти, смена системного промпта) или кэш истёк, и хвост
        прочитан заново за полную цену. Первый запрос после старта сравнить не с чем: о нём
        сообщаем, только если разговор уже шёл (в памяти есть ответы), а из кэша не взято ничего.
        В новом разговоре кэшу взяться неоткуда — это не сброс.
        """
        before, self._cached_tokens_before = self._cached_tokens_before, cached_tokens
        if before is None:
            ongoing = any(turn.get("role") == "assistant" for turn in self.agent.memory._turns)
            lost = ongoing and cached_tokens == 0
        else:
            lost = cached_tokens < before
        if lost:
            def spaced(n): return f"{n:,}".replace(",", " ")
            await self.agent.transport.send_memory_info(
                f"⚠️ Кэш сброшен: заново прочитано {spaced(input_tokens - cached_tokens)} из {spaced(input_tokens)} токенов",
            )

    async def llm(self, tool_choice: str = None, parallel_tool_calls: bool = None,
                  temperature: float = 1.0, max_tokens: int | None = None,
                  system_prompt: str | None = None):
        raise NotImplementedError

    async def close(self):
        pass
