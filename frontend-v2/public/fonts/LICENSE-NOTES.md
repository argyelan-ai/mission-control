# Bundled fonts

- **SymbolsNerdFontMono-Regular.ttf** — Symbols Nerd Font Mono (icons only),
  (c) Nerd Fonts contributors, MIT/OFL per glyph source
  (https://github.com/ryanoasis/nerd-fonts)

The symbols font follows Geist Mono in the xterm.js terminal views so agent TUIs (Claude Code, omp)
render their logos, powerline segments and Nerd-Font icons identically in
every browser, regardless of locally installed fonts.
Geist and Geist Mono (variable, Latin) — SIL Open Font License 1.1, (c) 2024 The Geist Project Authors
(https://github.com/vercel/geist-font)

General Sans is NOT in this repository and must not be added: the ITF Free Font
License allows self-hosting for one's own app but not passing the files on in a
repository (https://www.fontshare.com/licenses/itf-ffl). Who wants it downloads
it there and puts GeneralSans-400/500/600.woff2 into `private/` in this folder
(ignored by git); without them the app uses Geist.
