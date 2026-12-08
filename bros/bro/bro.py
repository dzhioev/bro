import bros.bro as bro
from bro.bro import BaseBro
from bro.datasources.references import permissions, permissions_cheatsheet
from bro.mcp import man


class Bro(BaseBro):
  name = 'bro'
  description = 'your go-to bro: a generic agent with default settings'
  tools = [man(permissions), man(permissions_cheatsheet)]
  spells = (bro.spells.ask, bro.spells.proxy, bro.spells.watch)
  system_prompt = 'You are a bro.'
