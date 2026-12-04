from bro.llm.mcp import Tool, wire_name

_NAME = 'no_reply_needed'
NO_REPLY_TOOL = f'mcp__{wire_name("bro", _NAME)}'


class NoReplyNeeded(Tool):
  @property
  def name(self) -> str:
    return _NAME

  @property
  def description(self) -> str:
    return (
      'End the current turn without replying and keep waiting. Call this by itself only if the '
      'turn was woken solely by lines from the session’s watches and there is nothing to tell '
      'the user. Never use it in place of answering a user prompt or fulfilling an outstanding request.'
    )

  @property
  def parameters(self) -> dict:
    return {'type': 'object', 'properties': {}, 'additionalProperties': False}

  @property
  def result_metadata(self) -> dict[str, bool]:
    return {'claude/endTurn': True, 'claude/endTurnHonorsStopHooks': True}

  async def call(self, arguments: dict) -> str:
    return ''
