# Owner preferences for academic and research group-meeting slides

Recorded at the owner's explicit request on 2026-11-03. Apply to this owner's research talks unless the current request says otherwise. These preferences do not prescribe a universal section count, duration, method list, or template for unrelated decks.

## Narrative and explanations

- Organize around research questions and mechanisms, then representative works. Keep motivation, general background, literature, and the presenter's own research distinguishable. Include an overview and clear section/appendix boundaries; give transitions enough context to be understood aloud.
- Make the deck support understanding and live explanation. Introduce a method family's common mechanism before its concrete papers, with comparable explanatory depth across families. Define every mathematical symbol needed for that slide: model, parameters, losses, data, inner updates, and outer objective.
- Concrete-paper slides need a relevant figure or table. For a mechanism explanation, use an architecture or process figure; a performance bar chart does not explain the mechanism. **General mathematical background slides may have no figure.** Do not remove useful mathematics merely to satisfy a blanket illustration rule.
- Avoid repeating the same work in several locations without a distinct purpose. Verify names, provenance, and current results against primary sources. A publication year belongs to the citation, not to an invented expanded method name.
- For research history, group representative attempts by mechanism and explain the design, observed result, failure interface, and resulting decision. Preserve useful accumulation and negative evidence without converting an untested hypothesis or limited failure into a universal conclusion.

## Layout, color, and wording

- Default to a white background with black body text, a restrained academic layout, and readable information density. Avoid blue body text, ornamental colors, and oversized numerical slogans. **Figures and charts should use colors that distinguish meaningful elements.** White/black slide typography does not require monochrome diagrams.
- Do not automatically add a subtitle beneath every title or a takeaway, caveat, or slogan at every page bottom. Divider slides use vertically centered main text without small secondary text. When deleting a subtitle, rebalance the layout instead of leaving its old empty space.
- Keep the information needed to explain the point. More text or more figures is acceptable when they make the explanation clearer; avoid both crowded prose and empty box-and-arrow diagrams created in the name of minimalism.
- Use direct, natural academic language. Avoid promotional, literary, or formulaic AI phrasing such as “更有意思的讲法”, “阅读入口”, “我的出发点”, “让修订有来源”, “最值得…”, or claims that a diagram magically makes the work understandable. Avoid chaining two colon-led explanations inside one bullet.

## Three different footer cases

- **External-paper slides:** preserve original scholarly citations in a consistent format. Removing small decorative text does not authorize removing citations.
- **The presenter's own research:** do not repeatedly show repository names, filesystem paths, or artifact provenance along the bottom. Keep detailed provenance in the source/notes or accompanying evidence bundle when needed.
- **Defensive microtext:** remove text whose only purpose is to preempt criticism. Keep material scientific limitations in the actual explanation where they affect interpretation, rather than accumulating tiny disclaimers.

## Architecture and whole-deck review

- Understand the real architecture before choosing regions, proportions, arrows, and hierarchy. If the architecture changed, update the figure's organization. Borrow visual principles from examples, not their unrelated module layout.
- A main diagram should expose the actual causal computation with enough meaningful detail to explain it. Move secondary implementation detail to a local expansion or appendix. Avoid both exhaustive implementation schematics and oversized empty colored blocks.
- Use only examples that the owner actually approved as style references. Do not promote a later rejected draft to an approved reference or infer approval from its recency.
- Render and visually inspect **every slide** for readable/missing/duplicated characters, arrows, line crossings, clipping, occlusion, alignment, balance, and whether the visual supports the explanation. Review the talk's sequence and transitions as well as individual page geometry. An automated overlap check alone is insufficient.
- Implement changes in the actual editable artifact and inspect its rendered output before claiming completion. When the owner explicitly says to record requirements and wait, record them and defer edits until the requested instruction arrives.
