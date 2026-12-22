from __future__ import annotations

import hdlib.verify as verify


def test_red_candidates_excludes_e2e_paths() -> None:
    assert verify.red_candidates(["e2e/web/lpn-entry/entry-ui.ts", "src/main.tsx"]) == (
        True,
        ["src/main.tsx"],
    )


def test_red_candidates_e2e_requires_exact_component() -> None:
    assert verify.red_candidates(["web/e2e/setup.ts", "src/e2extra/impl.ts", "docs.md"]) == (
        True,
        ["src/e2extra/impl.ts"],
    )
