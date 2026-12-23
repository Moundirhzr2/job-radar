# Design

A radar, not a job board: white cards on cool paper, black pills, one hot colour, and dots.

## Rules
- **One bold element per view.** Home: France drawn as a halftone by the offers themselves. Search: the
  list reordering itself when the re-ranker answers. Tracker: one dot per application. Everything else stays quiet.
- **One accent**, magenta: what the radar found, what is selected. Contract kinds keep three soft tints.
- **Type**: Geist, tight and large for titles; Geist Mono for ranks and counts.
- **Radii**: cards 22 px, fields and buttons fully round, tags 6 px.
- **Few words**: numbers and short labels; the rest sits behind a click.

## Motion
| What | How | Why |
|---|---|---|
| Halftone France | dots grow from the centre, a sweep lights them, the cursor swells them | shows where the offers are |
| Re-ranking | rows glide from their hybrid rank to their final rank | shows what the re-ranker changed |
| Map pins | appear outwards from the town, or in rank order | says where to look first |
| Search on the map | a beam turns while the server works | waiting has a shape |
| List and offer | slide in the direction of travel | keeps your bearings |

Durations 160 to 700 ms, `cubic-bezier(0.16, 1, 0.3, 1)`, `transform` and `opacity` only. The sweep stops
after two turns. `prefers-reduced-motion` turns everything off.
