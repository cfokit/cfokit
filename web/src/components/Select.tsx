import { useId, type ComponentProps } from "react";

interface SelectOption {
  value: string;
  label: string;
}

interface SelectProps extends Omit<ComponentProps<"select">, "id" | "className" | "children"> {
  /** What is being chosen, above it, in sentence case. */
  label: string;
  /** The choices, in the order they are offered. */
  options: readonly SelectOption[];
  /** Help text below the control. */
  help?: string | undefined;
  /** What is wrong and what to do, shown below the control and announced with it. */
  error?: string | undefined;
}

/**
 * A labeled choice among a short, known list: the browser's own control, so a phone opens its
 * own picker and every keyboard and screen reader already knows it. Styled as `TextField` is,
 * with the chosen text at `input` size so iOS Safari does not zoom.
 */
export function Select({ label, options, help, error, ...select }: SelectProps) {
  const id = useId();
  const helpId = help === undefined ? undefined : `${id}-help`;
  const errorId = error === undefined ? undefined : `${id}-error`;
  const describedBy = [helpId, errorId].filter(Boolean).join(" ") || undefined;
  return (
    <div className="flex flex-col gap-2">
      <label htmlFor={id} className="text-label text-ink">
        {label}
      </label>
      <select
        id={id}
        aria-describedby={describedBy}
        aria-invalid={error === undefined ? undefined : true}
        className={[
          "min-h-target-min w-full rounded-sm border bg-surface px-3 text-input text-ink",
          error === undefined ? "border-control-border" : "border-danger",
        ].join(" ")}
        {...select}
      >
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
      {help !== undefined && (
        <p id={helpId} className="text-caption text-ink-muted">
          {help}
        </p>
      )}
      {error !== undefined && (
        <p id={errorId} className="text-caption text-danger">
          {error}
        </p>
      )}
    </div>
  );
}
