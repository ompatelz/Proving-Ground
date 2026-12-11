from proving_ground.sandbox import agent_command


def test_anvil_command_defaults_to_the_documented_wrapper_and_can_be_overridden():
    assert agent_command("anvil", {}) == ["anvil-pg-adapter"]
    assert agent_command("anvil", {"command": []}) == ["anvil-pg-adapter"]
    assert agent_command("anvil", {"command": ["x", "--y"]}) == ["x", "--y"]
