from defense_deck.llm.chat import ChatClient


def test_chat_client_counts_calls_for_offline_completer() -> None:
    chat = ChatClient(complete=lambda system, user: '{"ok": true}')

    chat.complete("system", "user")
    chat.complete("system", "user")

    usage = chat.usage_snapshot()
    assert usage.calls == 2
    assert usage.total_tokens == 0
