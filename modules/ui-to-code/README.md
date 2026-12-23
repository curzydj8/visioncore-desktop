# ui-to-code — VisionCore elements -> UIX-IR -> generated code

Minimal integration prototype, 2026-12-23 (Zhang approved). Connects
VisionCore's structured perception to code-image-agent's code generation:

```
win-agent /elements (UIA) ─┐
AT-SPI elements            ├─> vc_to_ir.elements_to_ir() ─> UIX-IR 1.0.0
RapidOCR items             ┘    (ocr_to_ir)                    │
                                                               v
                        code-image-agent POST /api/convert {"ir":…, "to":…}
                                                               │
                        html / react / vue / flutter / svg / canvas /
                        swiftui / compose / svelte / angular
```

Why: code-image-agent's image recognition is empty out of the box (OCR
model + onnxruntime not in its package; verified 2026-12-23), but its
IR -> code path works. VisionCore already produces element structure,
so this adapter feeds structure instead of pixels — no OCR model needed
on the generation side. Reverse direction (render generated UI, screenshot,
VisionCore visual check) is future work, not in this prototype.

## Status / evidence

- **Sample data only — NOT real-machine validated.** ai host was offline;
  `sample_elements.json` is hand-written in win-agent element format
  (login window, 12 elements), clearly labelled in the file.
- Adapter tests: 10/10 with live service, 9/10 + 1 skipped without
  (`python3 -m unittest test_vc_to_ir -v`; live roundtrip gated on
  `CIA_API` env so absence never fakes a pass).
- Live roundtrip 2026-12-23 on this VM: built code-image-agent from the
  supplied source tarball (`cargo build -p api`, ~66 s; note /tmp tmpfs
  512M fills during build — build under ~ with TMPDIR set), ran it on
  127.0.0.1:18787, converted the sample to html/react/vue/flutter —
  all rc=0, `validation_ok=True`, generated code contains 欢迎回来 /
  账号 / 密码 / 忘记密码 / 登录 / 微信 / 扫码. Outputs kept in
  `examples/generated-from-sample.{html,tsx}`.
- Not wired into console/middle layer; no production path touched.

## Mapping

control_type -> IR kind: window/pane/group/document/tab/toolbar/menu/
datagrid -> container; button/splitbutton/menuitem/tabitem/checkbox/
radiobutton -> button; edit/combobox/spinner/slider/progressbar ->
input; text/static/label -> text; hyperlink -> link; image -> image;
list/tree -> list; listitem/treeitem/dataitem -> list_item;
separator -> divider; anything else -> unknown.
Tree rebuilt from `parent_id` (orphans -> root). `bbox` -> IR `bounds`
+ width/height style. Input `name` -> placeholder+label, `value` ->
text. `automation_id`/`control_type`/`source`/`disabled` kept in props.
Offscreen elements dropped by default; unnamed empty containers pruned
by default (both switchable). Container direction inferred row/column
from child bounds. Node ids sanitized unique (IR validation requires).

## Usage

```bash
# IR only
python3 vc_to_ir.py sample_elements.json --ir-only
# generate (code-image-agent must be running; CIA_PORT default 8787)
python3 vc_to_ir.py sample_elements.json --target react \
    --api http://127.0.0.1:8787 --title 登录
# OCR items instead of elements
python3 vc_to_ir.py ocr.json --ocr --target html
```

Python API: `elements_to_ir`, `ocr_to_ir`, `convert`,
`elements_to_code` (stdlib only; failures raise, never fake success).
If the service has `CIA_API_TOKEN` set, pass `--token` / `token=`.

## Known gaps

- Checkbox/radio/slider semantics collapse to button/input (IR has no
  such kinds); `disabled` is in props but generators ignore it
  (sample's disabled 扫码 renders as a normal button).
- No color/font extraction (elements carry none); layout is flex
  row/column only, absolute bounds preserved in IR but not rendered.
- Heading detection: none (all text -> text; could use font size when
  a source provides it).
- Real-machine validation pending: capture a real `/elements` snapshot
  on ai (win-agent or AT-SPI), run it through, eyeball the result.
  Next step after that: console panel + auth on the Rust service
  before any non-loopback exposure.
