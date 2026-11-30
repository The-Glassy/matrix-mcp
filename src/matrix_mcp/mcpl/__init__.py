"""MCPL (MCP Live) for the stdio server: Matrix rooms as live channels.

A host that advertises `experimental.mcpl` in `initialize` gets, on top of the unchanged MCP
tools: every joined room registered as a channel, new messages pushed as `channels/incoming`,
`channels/publish` to post, and `channels/typing`. A plain MCP host sees exactly the upstream
server; nothing here runs unless the host negotiates MCPL and grants the feature set.

While the listener runs it is the only holder of the device's encryption store: it receives
room keys through its own /sync, and tool calls in the same process borrow its session.
"""

MCPL_VERSION = "0.5"
