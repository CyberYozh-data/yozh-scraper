import asyncio
import os
from langchain_anthropic import ChatAnthropic
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.prebuilt import create_react_agent
from langchain_core.messages import HumanMessage, AIMessage

SYSTEM_PROMPT = """You are a research assistant that can search the web
(run_search) and read pages (fetch_contents). Answer from what the pages say
and name the URLs you used."""


async def main():
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("Error: set the ANTHROPIC_API_KEY environment variable")
        return

    llm = ChatAnthropic(model="claude-sonnet-4-6", api_key=api_key)

    client = MultiServerMCPClient({
        "open-scraper": {
            # The agent surface: two tools that answer in the call. /mcp has
            # the whole toolbox (job polling, presets, proxy knobs).
            "url": "http://localhost:8000/mcp/agent",
            "transport": "streamable_http",
        }
    })
    tools = await client.get_tools()
    print(f"Connected. Tools: {[t.name for t in tools]}\n")

    agent = create_react_agent(llm, tools, prompt=SYSTEM_PROMPT)

    history = []
    print("Agent ready. Enter your request (or 'exit' to quit)\n")

    while True:
        user_input = input("You: ").strip()
        if not user_input or user_input.lower() == "exit":
            break

        history.append(HumanMessage(content=user_input))

        result = await agent.ainvoke({"messages": history})
        messages = result["messages"]

        last_ai = next(
            (m for m in reversed(messages) if isinstance(m, AIMessage)),
            None
        )

        if last_ai:
            print(f"\nAgent: {last_ai.content}\n")
            history = messages


if __name__ == "__main__":
    asyncio.run(main())
