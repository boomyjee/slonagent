from agent import Skill, bypass


class WebTransportSkill(Skill):
    def __init__(self, transport):
        self.transport = transport
        super().__init__()

    @bypass("web", "Ссылка на веб-интерфейс", standalone=True)
    async def web_command(self, args: str) -> str:
        return f"🖥 {await self.transport.fork.get_url('/')}"
