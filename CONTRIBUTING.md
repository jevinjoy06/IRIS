# Contributing

Thanks for looking. A few notes, since this is a small project.

- **All rights reserved.** There is no licence file, so pull requests cannot be merged. Issues, bug reports and ideas
  are welcome.
- **Bugs.** Open an issue with what you did, what you expected, what happened, your Windows and Python versions, and the
  output of `python -m hub doctor` (it redacts secrets; skim it anyway).
- **Security problems** go through [SECURITY.md](SECURITY.md), not a public issue.
- **Checks used here:** `python -m pytest -q` and `ruff check hub scripts packaging tests`.
- **Never** put tokens, personal paths, real mail or screenshots from a live hub in an issue or a patch.
