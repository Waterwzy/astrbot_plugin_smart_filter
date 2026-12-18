"""Stand-in for ``astrbot.api.provider``."""


class ProviderRequest:
    def __init__(self, contexts=None, image_urls=None, audio_urls=None, prompt=None):
        self.contexts = contexts if contexts is not None else []
        self.image_urls = list(image_urls or [])
        self.audio_urls = list(audio_urls or [])
        self.prompt = prompt
