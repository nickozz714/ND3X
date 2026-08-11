"""Playground-CLI-isolatie: de uitgeklede Claude Code CLI mag alleen de
ND3X-gatewaytools; native tools zijn hard uit. De gateway-config draagt de
playground-binding mee zodat de guarded container-shell beschikbaar is en de
tool-execute in de container + door de data-guard draait."""
from services.providers.claude_code_provider import ClaudeCodeChatProvider, NATIVE_TOOL_GROUPS
from services.mcp.mcp_gateway import mcp_config_for_cli


def test_agentic_nd3x_only_disables_native_tools():
    prov = ClaudeCodeChatProvider(default_model="haiku", agentic=True, nd3x_only=True, max_turns=50)
    cmd = prov._build_cmd("haiku", "sys prompt")
    joined = " ".join(cmd)
    assert "--permission-mode bypassPermissions" in joined
    # ND3X-gatewaytools + WebSearch (altijd toegestaan) — de rest niet.
    assert "--allowedTools" in cmd
    allow = cmd[cmd.index("--allowedTools") + 1]
    assert "mcp__nd3x" in allow and "WebSearch" in allow
    # Álle native tools geweigerd, BEHALVE WebSearch; WebFetch blijft dicht.
    assert "--disallowedTools" in cmd
    disallow = cmd[cmd.index("--disallowedTools") + 1]
    assert "WebSearch" not in disallow.split(",")
    assert "WebFetch" in disallow.split(",")
    for names in NATIVE_TOOL_GROUPS.values():
        for tool in names.split(","):
            if tool == "WebSearch":
                continue
            assert tool in disallow, f"native tool {tool} niet geweigerd"


def test_agentic_without_nd3x_only_keeps_default():
    prov = ClaudeCodeChatProvider(default_model="haiku", agentic=True, nd3x_only=False)
    cmd = prov._build_cmd("haiku", None)
    # Geen harde native-blokkade wanneer nd3x_only uit staat (bestaand gedrag).
    assert "--disallowedTools" not in cmd


def test_gateway_config_carries_playground_binding():
    cfg = mcp_config_for_cli(playground_id="pg-xyz")
    env = cfg["mcpServers"]["nd3x"]["env"]
    assert env.get("ND3X_GATEWAY_PLAYGROUND") == "pg-xyz"
    # Zonder binding geen playground-env (gateway exposeert dan geen shell).
    cfg2 = mcp_config_for_cli()
    assert "ND3X_GATEWAY_PLAYGROUND" not in cfg2["mcpServers"]["nd3x"]["env"]
