# Website assets

The website keeps its assets on the same origin. All sample amounts and entities in the interactive challenge are illustrative.

| Files | Source and use |
| --- | --- |
| `day.webp` | Original AI-generated landscape made for this site. CSS supplies the night treatment. `home.js` renders the reflections and pointer ripples. |
| `crystal.js` and `pond.js` | The fish is made from a tapered body mesh, fin surfaces, eyes and barbels. The same traveling wave moves the pieces. No external model or video is needed. |
| `inter.woff2`, `serif.woff2`, `fira.woff2` | Inter Tight, Instrument Serif and Fira Code from the original embedded fonts. The font notices remain in index.html. |
| `challenge.js` and [challenge.html](challenge.html) | The challenge at `/demo/challenge`. Its invoices, koi and pond are drawn in code, so it has no pictures of its own. The page also carries two small subsets with only the rupee sign, from Inter and Fira Code. Both fonts use the SIL Open Font License, and the notice is in the page source. |
| `three/` | Three.js 0.170.0, and the room lighting environment. Imports point to the local module. The package license is in [three/LICENSE](assets/three/LICENSE). |
| `/tour.mp4` | The [76-second film](../docs/media/settlebot-film.mp4) with WebVTT captions converted from its SRT. It describes an earlier evaluation. |
| `/static/mark.svg`, `/static/ledger.svg` | The existing console artwork in [settlebot/web/static](../settlebot/web/static). |

Keep the HTML, CSS and JavaScript references in sync if a file changes name. The server caches static resources for an hour. Reload without the browser cache when checking a new version.
