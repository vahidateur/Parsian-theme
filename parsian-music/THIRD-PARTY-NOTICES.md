# Third-Party Notices and Licensing Inventory

This file records third-party components, external services, and assets whose
licensing or provenance could not be fully established from repository evidence.
It is part of the project's licensing documentation and does not modify any
license text.

Paths in this file are relative to the repository root. Copies placed inside the
theme or plugin directories keep the same wording for consistency; interpret the
paths relative to their original repository location.

The project's original source code is dual-licensed under Apache-2.0 OR
GPL-2.0-or-later. **Nothing in this file is relicensed by that grant.**

## Classification summary

| Class | Description | Treatment |
|---|---|---|
| 1 | Original project code | Apache-2.0 OR GPL-2.0-or-later (see `LICENSE`, `NOTICE`) |
| 2 | Third-party code with known license | Used under its own license; attribution recorded below |
| 3 | Third-party assets with known license | Used under its own license; attribution recorded below |
| 4 | Assets with unclear or unverified provenance | **Excluded** from the project license grant; owner confirmation required |
| 5 | Generated/compiled artifacts | Not separately licensed; provenance noted below |

## 1. Original project code

The PHP, JavaScript, and CSS authored for this repository (theme `parsian-music/`,
companion plugin `parsian-assistant/`, governance scripts `.agents/`, and local
tooling) is original project code, subject to the dual-license structure above.
This classification is based on the repository's declared authorship; it is not
a legal determination of copyright ownership. The repository owner should
confirm that all contributions were made by the copyright holder or under terms
that permit this dual licensing.

## 2. Third-party code with known licenses

### jsdom 31.0.0

- Type: Development dependency (JavaScript test environment)
- Source: <https://github.com/jsdom/jsdom>
- Declared in: `wp-local/tests/js/package.json`
- License: MIT
- Redistribution: Not distributed in the theme or plugin ZIP archives. It is
  installed locally/CI via `npm ci` for popup regression tests only.
- Attribution: Copyright jsdom contributors; MIT license terms apply to the
  dependency. No jsdom source is vendored in this repository.

### jQuery

- Type: JavaScript library
- Source: <https://jquery.com/>
- Usage: `wp_enqueue_script( 'jquery' )` via WordPress core; `admin.js` and
  `admin-ui.js` consume the `jQuery` global.
- License: MIT (as distributed by WordPress; WordPress core is GPL-2.0-or-later)
- Redistribution: Not bundled in this repository; provided by WordPress.

### WordPress, WP-CLI, MySQL, MariaDB, Node.js, npm

- Type: Runtime, CI, and development tooling
- Redistribution: Not bundled in this repository. CI downloads or provisions
  these tools at run time. Their own licenses apply.

## 3. Third-party assets with known licenses

### Vazirmatn font

- Type: Web font
- Source: <https://github.com/rastikerdar/vazirmatn>
- Provider: Google Fonts (`https://fonts.googleapis.com/css2?family=Vazirmatn:...`)
- License: SIL Open Font License, Version 1.1 (OFL-1.1)
- Redistribution: The font files are **not** bundled in this repository. The
  theme links to Google Fonts at run time. OFL-1.1 applies to the font software;
  the theme's own code is not relicensed by OFL-1.1.
- Attribution: Vazirmatn by Saber Rastikerdar and contributors, licensed under
  the SIL Open Font License 1.1.

## 4. Assets with unclear or unverified provenance (EXCLUDED)

### AI-generated asset provenance (owner statement)

The repository owner has clarified that the 17 raster images, the 6 teacher SVG
illustrations, `icons.svg`, and `screenshot.png` were **generated using AI tools**.
This is recorded here as owner-provided provenance, not as independently verified
service or copyright information.

Independent inspection found:

- **No generation records, prompts, dates, or service names** in the repository,
  its Git history, or asset metadata. All listed assets were added in a single
  commit (`b723584`, 2026-11-07) whose message is a release summary, not a
  generation record.
- The raster files contain **no EXIF/XMP copyright, artist, or software tags**.
  Their dimensions are consistent with common AI image output sizes, but this is
  not evidence of a particular provider.
- The teacher SVGs are **vector markup** with project-specific Persian text
  (for example, `استاد پیانو` and `تصویر نمونه`). They are source files rather than
  raster AI output. No provider or generation metadata is present.
- `icons.svg` is a hand-editable symbol sprite of simple vector paths. No
  third-party attribution or generation metadata is present.
- The theme README documents **human cleaning/cropping** of several raster files
  so that overlaid text and a play button from a reference screenshot would not
  appear in cards. Those files are therefore **human-modified AI-generated
  assets**. The origin and rights of the "reference screenshot" are not
  documented.
- `screenshot.png` is a 1200×900 theme screenshot. Repository evidence indicates
  it is a **composite** of the rendered theme and the AI-generated images; it is
  not independently established as an AI-generated output.

Because the service provider, its terms of use, commercial-use permission,
generation dates, and the presence of third-party elements in any source or
reference material are **not documented**, this review cannot determine whether
redistribution is permitted or whether copyright subsists in the outputs.
No exclusive copyright ownership or unrestricted license is claimed.

**Recommendation:** These assets remain **excluded** from the project's
Apache-2.0 / GPL-2.0-or-later grant. The owner should record, for each asset: the
service used, generation date, applicable terms (including commercial use and
redistribution), any human modifications, and confirmation that no third-party
material was incorporated. The exclusions should then be reassessed.

The following files are present in the repository; exclusion is retained because
the AI service terms and rights remain unverified.

| Resource | Type | Path | Source / copyright | License | Redistribution status |
|---|---|---|---|---|---|
| conductor.jpg | Photograph/illustration | `parsian-music/assets/images/conductor.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| dept-kids.jpg | Photograph/illustration | `parsian-music/assets/images/dept-kids.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| dept-persian.jpg | Photograph/illustration | `parsian-music/assets/images/dept-persian.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| dept-piano.jpg | Photograph/illustration | `parsian-music/assets/images/dept-piano.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| dept-strings.jpg | Photograph/illustration | `parsian-music/assets/images/dept-strings.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| dept-theory.jpg | Photograph/illustration | `parsian-music/assets/images/dept-theory.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| dept-vocal.jpg | Photograph/illustration | `parsian-music/assets/images/dept-vocal.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| duet.webp | Photograph/illustration | `parsian-music/assets/images/duet.webp` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| hall.jpg | Photograph/illustration | `parsian-music/assets/images/hall.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| hero.jpg | Photograph/illustration | `parsian-music/assets/images/hero.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| masterclass.webp | Photograph/illustration | `parsian-music/assets/images/masterclass.webp` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| portrait-persian.webp | Photograph/illustration | `parsian-music/assets/images/portrait-persian.webp` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| portrait-theory.webp | Photograph/illustration | `parsian-music/assets/images/portrait-theory.webp` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| portrait-vocal.webp | Photograph/illustration | `parsian-music/assets/images/portrait-vocal.webp` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| student-after.webp | Photograph/illustration | `parsian-music/assets/images/student-after.webp` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| student.jpg | Photograph/illustration | `parsian-music/assets/images/student.jpg` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| teacher-karimi.webp | Photograph | `parsian-music/assets/images/teacher-karimi.webp` | Owner states AI-generated; no provider or terms documented; no EXIF tags | Unknown | Excluded |
| teacher-kids.svg | SVG illustration | `parsian-music/assets/images/teacher-kids.svg` | Owner states AI-generated; no provider or generation record; vector source present | Unverified | Excluded pending confirmation |
| teacher-persian.svg | SVG illustration | `parsian-music/assets/images/teacher-persian.svg` | Owner states AI-generated; no provider or generation record; vector source present | Unverified | Excluded pending confirmation |
| teacher-piano.svg | SVG illustration | `parsian-music/assets/images/teacher-piano.svg` | Owner states AI-generated; no provider or generation record; vector source present | Unverified | Excluded pending confirmation |
| teacher-placeholder.svg | SVG illustration | `parsian-music/assets/images/teacher-placeholder.svg` | Owner states AI-generated; no provider or generation record; vector source present | Unverified | Excluded pending confirmation |
| teacher-theory.svg | SVG illustration | `parsian-music/assets/images/teacher-theory.svg` | Owner states AI-generated; no provider or generation record; vector source present | Unverified | Excluded pending confirmation |
| teacher-vocal.svg | SVG illustration | `parsian-music/assets/images/teacher-vocal.svg` | Owner states AI-generated; no provider or generation record; vector source present | Unverified | Excluded pending confirmation |
| icons.svg | SVG icon sprite | `parsian-music/assets/icons.svg` | Owner states AI-generated; no provider or generation record; simple vector paths | Unverified | Excluded pending confirmation |
| screenshot.png | Theme screenshot | `parsian-music/screenshot.png` | Owner states AI-generated; repository evidence indicates composite theme screenshot | Unverified | Excluded pending confirmation |

### Note on the screenshot and demo content

The theme README describes the teacher images as demo/sample content and
instructs operators to replace them with real teacher images. It also records
that several raster files were **cleaned/cropped** so that text and a play button
from a reference screenshot would not appear in cards. Those files are therefore
human-modified AI-generated assets. The origin and rights of that reference
screenshot are not documented. `screenshot.png` is a composite theme screenshot
that may incorporate the excluded images. Treat all of these files as
placeholders, not as licensed stock assets.

### Recommended owner actions

1. Record, for each AI-generated asset: the service used, generation date,
   applicable terms (including commercial use and redistribution), and any human
   modifications (cleaning, cropping, compositing, or markup editing).
2. Confirm that no third-party material was incorporated into the outputs or the
   reference screenshot; if it was, document its license and attribution.
3. Reassess the exclusions only after that evidence exists. Do not claim
   exclusive copyright or unrestricted licensing without a documented basis.
4. If provenance cannot be established, replace the assets with original
   photography or assets carrying a documented, GPL-compatible license.
5. Record the source URL, copyright holder, and license for each replacement in
   this file.

## 5. Generated and compiled artifacts

- `wp-local/tests/js/package-lock.json` — generated by npm; describes the jsdom
  dependency tree and integrity hashes. It is not a creative work of the project.
- `.github/workflows/` — original project CI configuration.
- No minified or compiled theme/plugin assets are committed; source files are
  served directly.

## External services

- **Google Fonts** (`fonts.googleapis.com`) — used to load the Vazirmatn
  stylesheet at run time. No font files are redistributed by this repository.
- **Bale** (`tapi.bale.ai`) and **Rubika** (`botapi.rubika.ir`) — optional
  messaging providers configured by the site administrator.
- **AI provider** — an OpenAI-compatible endpoint configured by the site
  administrator. No provider credentials or content are included in this
  repository.

These services are governed by their own terms. This repository does not grant
rights to use them.

## Verification status

- Repository evidence: file inventory, headers, manifests, and metadata checked.
- Image EXIF metadata: no copyright/artist/source tags found in the raster files.
- No third-party license files were present in the repository before this
  document was added.
- This inventory is a good-faith technical assessment, not legal advice. The
  repository owner should obtain qualified legal review before commercial
  redistribution or WordPress.org submission.
