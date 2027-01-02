# Third-Party Notices

## Dashboard fonts

The rhythm dashboard skins serve the following fonts locally. Each file retains its own
copyright notice and is distributed under the SIL Open Font License 1.1.

- [Pretendard Variable v1.3.9](https://github.com/orioncactus/pretendard/releases/tag/v1.3.9), Copyright (c) 2021, Kil Hyung-jin. Reserved Font Name Pretendard. Original, unmodified WOFF2. [License](../../bridge_mcp/dashboard_assets/fonts/Pretendard-OFL.txt).
- [Exo 2 Italic 2.010](https://github.com/google/fonts/tree/ba5b6e57f9ba58c967fbe54dafb5eaa12fcc77c9/ofl/exo2), Copyright 2013 The Exo 2 Project Authors. Variable TTF converted to WOFF2 with fontTools, no glyph changes. [License](../../bridge_mcp/dashboard_assets/fonts/Exo2-OFL.txt).
- [Cinzel 2.000](https://github.com/google/fonts/tree/ba5b6e57f9ba58c967fbe54dafb5eaa12fcc77c9/ofl/cinzel), Copyright 2020 The Cinzel Project Authors. Variable TTF converted to WOFF2 with fontTools. [License](../../bridge_mcp/dashboard_assets/fonts/Cinzel-OFL.txt).
- [Nunito 3.602](https://github.com/google/fonts/tree/ba5b6e57f9ba58c967fbe54dafb5eaa12fcc77c9/ofl/nunito), Copyright 2014 The Nunito Project Authors. Variable TTF converted to WOFF2 with fontTools. [License](../../bridge_mcp/dashboard_assets/fonts/Nunito-OFL.txt).
- [Outfit 1.100](https://github.com/google/fonts/tree/ba5b6e57f9ba58c967fbe54dafb5eaa12fcc77c9/ofl/outfit), Copyright 2021 The Outfit Project Authors. Variable TTF converted to WOFF2 with fontTools. [License](../../bridge_mcp/dashboard_assets/fonts/Outfit-OFL.txt).

## Local dashboard theme lettering

The following PNGs restore the local dashboard artwork. They retain the original
lettering as pixels, not as installable typefaces. The fonts above are the dashboard's
text fonts, not a claim about the fonts used by the game software. Game marks and
artwork belong to their respective owners and are not covered by the font licenses.

- `pendual.png`: [beatmania IIDX 22 PENDUAL, KONAMI](https://p.eagate.573.jp/game/2dx/22/p/images/sp/common/title_sub.jpg).
- `knit.png`: [jubeat knit, KONAMI, via 4Gamer](https://www.4gamer.net/games/116/G011665/20100729017/TN/008.jpg).
- `technika2.png` and `technika2-pop.png`: DJMAX TECHNIKA 2 (Pentavision / NEOWIZ), [title](https://m.coinopexpress.com/img_machines/ss_8593_1.jpg) and [POP MIXING strip](https://m.coinopexpress.com/img_machines/ss_8593_5.jpg) cropped from the local copies of the Coinopexpress images.

## Local dashboard marks

These images identify the corresponding service, not the bridge itself. They remain
the property of their respective owners. They are **not** OFL assets, and their
inclusion for local display is not a grant of redistribution or endorsement.
The service PNGs in `bridge_mcp/dashboard_assets/marks/` are unmodified.

- Anthropic: [Claude](https://claude.com/icon.png) · [trademark guidelines](https://www.anthropic.com/legal/trademark-guidelines).
- OpenAI: [Codex app](https://images.ctfassets.net/kftzwdyauwt9/YgXvGzKvVcDvpJGOFyroe/777616dd860276400c9c955688dce373/codex-app.png.png) from [Codex](https://openai.com/codex/), and the [ChatGPT icon](https://chatgpt.com/cdn/assets/startup-v2/optimized/assets/favicon-180x180.9e0103ce69.png) for the ChatGPT-hosted Dot lane · [brand guidelines](https://openai.com/brand/).
- Google: [Antigravity](https://antigravity.google/assets/image/antigravity-logo.png) and [Gemini](https://www.gstatic.com/lamda/images/gemini_sparkle_4g_512_lt_f94943af3be039176192d.png).
- [OpenCode](https://opencode.ai/brand): [light](https://opencode.ai/brand/files/opencode-logo-light.png) and [dark](https://opencode.ai/brand/files/opencode-logo-dark.png).
- [CommandCode](https://commandcode.ai/favicon/2024/android-chrome-192x192.png) and [Exa](https://exa.ai/apple-touch-icon.png?v=2026-12-01).

## opencodex

Parts of the Google Antigravity protocol implementation in
`backends/antigravity.py` and `backends/antigravity_auth.py` are reimplemented
from the MIT-licensed opencodex project:

- https://github.com/lidge-jun/opencodex
- Copyright (c) 2026 opencodex contributors

MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## OpenAI Codex `github` plugin skills

`claude/skills/gh-fix-ci/`, `claude/skills/gh-address-comments/`, and
`claude/skills/yeet/` are adapted from the `gh-fix-ci`, `gh-address-comments`,
and `yeet` skills of OpenAI's Codex `github` plugin (openai-curated marketplace,
revision 2f1a8948), distributed under the Apache License, Version 2.0.
Copyright OpenAI. The full license text is the `LICENSE.txt` inside each skill
folder.

`claude/skills/github/` is adapted from the plugin's `github` umbrella skill.
That skill folder ships no license file of its own; the plugin manifest
(`.codex-plugin/plugin.json`) declares `"license": "MIT"`, so the standard MIT
text is reproduced in `claude/skills/github/LICENSE.txt`. The three sibling
skills' own Apache-2.0 texts take precedence for those skills.

Modifications (stated per Apache-2.0 section 4(b)): in each `SKILL.md`, the
plugin's GitHub connector (MCP app) references were replaced with `gh` CLI
equivalents, the Codex sandbox network note was dropped, and an install path
plus a "Provenance" section were added; in `yeet` the `codex/` branch prefix
and `[codex]` PR-title prefix were generalized to repository conventions.
`agents/openai.yaml` and icon assets were not copied. The bundled scripts
(`inspect_pr_checks.py`, `fetch_comments.py`) are byte-for-byte unmodified.

## OpenAI Codex system skills bundle

`claude/skills/imagegen/`, `claude/skills/openai-docs/`,
`claude/skills/skill-creator/`, and `claude/skills/skill-installer/` are adapted
from the same-named skills of the Codex system skills bundle (shipped with the
Codex CLI under `skills/.system`), distributed under the Apache License,
Version 2.0. Copyright OpenAI. The full license text is the `LICENSE.txt`
inside each skill folder.

Modifications (stated per Apache-2.0 section 4(b)), all confined to each
`SKILL.md` and listed in its "Provenance" section: Codex built-in tool
references (image tool, image viewer, Codex search tooling) were replaced with
environment-tool wording; install and save paths were changed from the Codex
skills directory to `~/.claude/skills`; the `skill-creator` UI-metadata section
(`agents/openai.yaml`) and its initializer/validator scripts were removed; the
`imagegen` prompt taxonomy, shared prompt schema, and examples were moved from
`SKILL.md` into `references/use-cases.md` (a new file cut from the original
`SKILL.md` text). Every original `scripts/` and `references/` file is
byte-for-byte unmodified. `claude/skills/imagegen/scripts/codex_image_gen.py`
is original to this repository (no OpenAI code): it replaces Codex's built-in
image tool by calling the Codex backend's hosted `image_generation` tool with
the user's own Codex login.

`claude/skills/browser-use/` is original authorship for this repository and
contains no OpenAI material: the Codex `browser` plugin
(`control-in-app-browser`) is proprietary and was not consulted for its text.

## OpenAI Codex `pdf` plugin skill

`claude/skills/pdf/SKILL.md` is adapted from the `pdf` skill of the Codex
primary-runtime `pdf` plugin, version 26.826.12353, whose manifest declares the
MIT License (reproduced in `claude/skills/pdf/LICENSE.txt`). Copyright OpenAI.
Modifications: the Codex artifact-operation marker step, the
`:codex-file-citation` response contract, and the Codex-runtime dependency
wording were removed; a pypdfium2 rendering fallback and a Windows install note
were added.

## Deliberately not redistributed

None of the following Codex material is in this repository. See README,
section "브릿지가 배포하는 Claude 스킬·에이전트".

- Proprietary by shipped license text: the primary-runtime `documents` skill
  (its `LICENSE.txt` forbids extracting, copying, or redistributing the
  materials outside OpenAI's services, overriding the manifest's MIT claim).
- Proprietary by manifest (`"license": "Proprietary"`): the `browser`
  (`control-in-app-browser`), `codex-app-tools`, `sites`, `visualize`,
  `deep-research-work`, `openai-templates`, `plugin-management`, and
  `template-creator` plugins.
- No license at all (all rights reserved by default): `plugin-creator` and
  `review-agent`.
- MIT by manifest but not ported: the primary-runtime `presentations` and
  `spreadsheets` skills. Their whole mechanism is bound to the Codex runtime
  (the `@oai/artifact-tool` library, workspace-dependency loading, artifact
  operation markers, container renderers) and they forbid the python-pptx /
  openpyxl route, so a copy would be dead text in Claude Code. The canonical
  Claude Code route for office files is Anthropic's `document-skills` plugin
  marketplace.
