"""Reproducible stress test for deterministic conversation analysis.

Runs synthetic 10k-message workloads and reports wall-clock time. No network,
ML models, external services, or real user data are involved.
"""
from dataclasses import replace
from time import perf_counter
from datetime import timedelta

from group_intelligence.analysis import AnalysisConfig, ConversationAnalyzer
from group_intelligence.ids import make_message_id, make_participant_id
from scripts.make_examples import GROUP, build


def run_case(name, messages):
    started = perf_counter()
    result = ConversationAnalyzer(
        None, AnalysisConfig(min_topic_messages=2, max_topics=50)
    ).analyze_messages(GROUP, messages)
    elapsed = perf_counter() - started
    assert result.message_count == len(messages), (name, result.message_count)
    print(f"{name}: {len(messages)} messages in {elapsed:.3f}s; "
          f"{len(result.topics)} topics; {len(result.participants)} participants")
    return elapsed


def main():
    template, _, _ = build()
    count = 10_000

    # High-overlap workload: many authors and repeated language patterns.
    repeated = [
        replace(template,
                id=make_message_id(GROUP, 20_000 + i),
                telegram_message_id=20_000 + i,
                participant_id=make_participant_id(GROUP, f"user{i % 500}"),
                timestamp=template.timestamp + timedelta(seconds=i),
                text=("обсуждаем общий проект бубен " +
                      ("срочно важно" if i % 3 else "план работа")),
                source_order=20_000 + i,
                reactions=())
        for i in range(count)
    ]
    run_case("repeated-language", repeated)

    # Adversarial workload: no shared lexical terms, which stresses topic
    # candidate selection and guards against quadratic scans over all clusters.
    distinct = [
        replace(template,
                id=make_message_id(GROUP, 40_000 + i),
                telegram_message_id=40_000 + i,
                participant_id=make_participant_id(GROUP, f"user{i % 500}"),
                timestamp=template.timestamp + timedelta(seconds=i),
                text=f"уникальныйтермин{i} отдельныйкод{i} тема{i}",
                source_order=40_000 + i,
                reactions=())
        for i in range(count)
    ]
    run_case("disjoint-topics", distinct)


if __name__ == "__main__":
    main()
