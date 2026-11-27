"""Web search tool backed by Tavily."""
import os


def search(query: str, max_results: int = 5) -> dict:
    api_key = os.environ.get("TAVILY_API_KEY", "")
    if not api_key:
        return {
            "ok": False,
            "error": "TAVILY_API_KEY not set — add it to hub/.env to enable web search",
        }
    try:
        from tavily import TavilyClient

        client = TavilyClient(api_key=api_key)
        response = client.search(query, max_results=max_results)
        from hub.privacy import egress
        egress.record("api.tavily.com", len(query), "web_search")      # the query is what left the machine
        results = [
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "snippet": r.get("content", ""),
            }
            for r in response.get("results", [])
        ]
        from hub.tools.web_fetch import mark_untrusted
        out = {"ok": True, "query": query, "results": results}
        return mark_untrusted(out, source="web") if results else out
    except Exception as e:
        # The exception text may echo remote-controlled content.
        from hub.tools.web_fetch import clean_echo, mark_untrusted
        return mark_untrusted({"ok": False, "error": clean_echo(e)}, source="web")
