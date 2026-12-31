-- civ6-mcp Hotseat Bridge: entry point of the InGame UI context.
-- All logic is in C6HotseatBridgeCore.lua. C6HB_Start() does nothing unless
-- the session is a local hotseat game.
include("C6HotseatBridgeCore")
C6HB_Start()
