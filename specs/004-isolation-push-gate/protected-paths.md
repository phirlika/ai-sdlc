# Protected Paths

Used by 003 risk tiers and 004 push gate and merge policy. An agent change that adds, edits,
deletes, renames or links to a match is blocked. Matching ignores letter case and applies at any
directory depth.

| Group | Patterns | Why |
|---|---|---|
| Pipelines | `.github/**` | Runs as soon as a change is pushed |
| Agent instructions | `AGENTS.md`, `SKILL.md`, `.ai-rules/**`, `.claude/**`, `.specify/**` | Changes how agents behave |
| Test bootstrap | `conftest.py`, `pytest.ini`, `tox.ini` | Can alter or disable tests |
| Build and scripts | `Makefile`, `setup.py`, `setup.cfg`, `pyproject.toml`, `package.json`, `Dockerfile*`, `*.sh` | Runs arbitrary commands |
| Dependencies | `requirements*.txt`, `*.lock`, `package-lock.json`, `pnpm-lock.yaml` | Brings in new code |
| Repository controls | `CODEOWNERS`, `.gitattributes`, `.gitmodules`, `.gitignore` | Changes review or content handling |
| Policy | `policy/**` | Defines the merge rules |
| Test files | `tests/**`, `test_*.py`, `*_test.py` | Only the test-writing role may add them (005) |

Rules:

1. Test files are the one exception: the push gate accepts them only when their content is
   byte-identical to the files recorded by the test-writing role for this run. Accepted test files
   do not raise the risk tier or count toward the size limit.
2. The whole `package.json` file is protected. The source design protects only its scripts; the
   wider rule is simpler to enforce.
3. Dependency changes cannot be published by agents in this build, even when the tier table
   rates a minor dependency as Medium.
4. Only the owner changes this list, by hand.
