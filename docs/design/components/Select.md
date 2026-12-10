# Select

A labeled choice among a short, known list, such as which account a bank account's activity
lands in. It is the browser's own control, so a phone opens its own picker and keyboards and
screen readers already know how to use it.

It looks like `TextField`: `surface` fill, `control-border` hairline, `radius-sm`, the label
`space-2` above in `label`, help below in `caption`. The chosen text is `input` (16px) on every
device, because iOS Safari zooms into anything smaller. An error puts `danger` on the border and a
sentence below, and is announced with the control.

Offer a way to choose nothing as an option in words ("Don't bring in"), not as an empty first
row. For a long list the person would rather type into, use a `TextField`.

Props: `label` (required), `options` (required: `{ value, label }` in the order offered), `help`,
`error`, and any `<select>` attribute: `value`, `defaultValue`, `onChange`, `name`, `required`,
`disabled`.

```html
<x-import
  component-from-global-scope="CFOKit.Select"
  label="Lands in"
  options='[{"value":"1000","label":"1000 Bank"}]'
></x-import>
```
