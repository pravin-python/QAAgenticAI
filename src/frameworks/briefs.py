from __future__ import annotations

"""Research briefs for the Framework Knowledge Agent, in the format the `deep-research` skill expects."""

from typing import List

from src.frameworks.detector import FrameworkFact
from src.frameworks.registry import FrameworkSeed, Topic, TOPICS, major_minor


def topic_brief(topic: Topic, fact: FrameworkFact, seed: FrameworkSeed) -> str:
    version = major_minor(fact.version)
    edition = f" (edition: {fact.edition})" if fact.edition else ""
    frontend = f" Storefront stack: {fact.secondary['frontend']}." if fact.secondary.get("frontend") else ""
    questions = "\n".join(f"- {q}" for q in topic.key_questions)
    roots = "\n".join(f"- {u}" for u in seed.doc_roots + seed.standards_urls)
    domains = ", ".join(seed.allow_domains)
    return (
        f"Research {topic.title} for {seed.display_name} {version}{edition}.{frontend}\n\n"
        f"Objective: Collect what the OFFICIAL documentation says about this topic, so that a QA agent can later explain how the "
        f"framework works and check customizations against it. Pack sections fed by this topic: {', '.join(topic.feeds)}.\n\n"
        f"Key questions:\n{questions}\n\n"
        f"Suggested sources (start here, follow links on the same hosts):\n{roots}\n\n"
        f"Constraints:\n"
        f"- Fetch pages ONLY with the `fetch_official_page` tool. It refuses anything outside: {domains}.\n"
        f"- Target version: {version}. State the version a rule applies to when the page says so.\n"
        f"- Label every finding `official` (framework vendor documentation or repository) or `community`.\n"
        f"- For every finding that could become a rule, copy ONE short sentence (or code line) EXACTLY as it appears in the fetched page, "
        f"in a line starting with `Quote:` right under the finding, followed by the page URL.\n"
        f"- Never put project code, project names or identifiers into anything you fetch or write.\n"
        f"- A missing answer is a gap. Never fill a gap from memory.\n"
        f"- Use at most about 15 tool calls."
    )


def build_briefs(fact: FrameworkFact, seed: FrameworkSeed) -> List[dict]:
    return [{"topic_id": t.topic_id, "title": t.title, "feeds": t.feeds, "brief": topic_brief(t, fact, seed)} for t in TOPICS]
