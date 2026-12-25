"""The games that share this Worker. An event without a `game` field is from the first one,
whose Log.luau predates the field."""

DEFAULT = "jan"
GAMES = (DEFAULT, "band")  # band = Rushing or Dragging?
CURRENT = "band"  # what the API and the README badges show when no game is asked for

# No longer tracked: their events are dropped and their stored rows are kept for good.
# To track a game again, take it out of here and deploy.
RETIRED = (DEFAULT,)
