"""Fishing pal tools (#74): read-only functions Claude calls through tool use.

- ``query``: trips, catches and spots from the log (#75)
- ``conditions``: forecast weather, tides, sun and moon for a spot and window (#76)
- ``tips``: tips relevant to a spot, season and conditions (#77)
- ``similar_trips``: past trips most like a trip or a spot at a moment (#78)
- ``recommend``: deterministic go/no-go with ranked spot and window
  candidates from forecast, similar trips and tips (#80)
- ``registry``: each tool as an Anthropic Messages API tool definition plus its
  Python callable, and helpers to run a ``tool_use`` block
- ``conversation``: the pal itself (#78), a manual tool-use loop over the
  registry with short per-chat memory; ``Pal.ask(chat_id, question)``

Every tool opens the database read-only and returns compact, JSON-serializable
dicts. Units follow the database: SI for conditions (m/s, degC, hPa, mm, m),
the sheet's lb / in for catch weights and lengths. Keys carry their unit.
"""
