import asyncio
from agent.orchestrator import NovaRetailOrchestrator

async def main() -> None:
    orchestrator = NovaRetailOrchestrator(session_id="interactive-cli")
    print("NovaRetail Support Agent initialized. Type 'exit' or 'quit' to stop.\n")

    while True:
        user_input = input("You: ").strip()
        if user_input.lower() in {"exit", "quit"}:
            print("Goodbye!")
            break

        reply = await orchestrator.run_turn(user_input)
        print(f"\nAgent: {reply}\n")

if __name__ == "__main__":
    asyncio.run(main())
