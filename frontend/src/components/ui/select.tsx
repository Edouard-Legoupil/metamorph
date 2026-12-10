import * as React from 'react';

/**
 * Native-select implementation of the shadcn-style Select API.
 *
 * The previous version was a set of inert wrappers (no Radix behind them), so
 * every <Select value onValueChange> in the app silently did nothing. This
 * renders a real <select>: SelectItem carries only {value, children}, and the
 * parent Select collects them (recursing through SelectTrigger/SelectContent)
 * into <option>s. That keeps the existing call sites working and makes the
 * controls actually usable and keyboard/screen-reader friendly.
 */

interface SelectItemProps {
  value: string;
  children?: React.ReactNode;
  disabled?: boolean;
}

const SelectItem: React.FC<SelectItemProps> = () => null;
SelectItem.displayName = 'SelectItem';

function collectItems(nodes: React.ReactNode, out: SelectItemProps[] = []): SelectItemProps[] {
  React.Children.forEach(nodes, (child) => {
    if (!React.isValidElement(child)) return;
    const el = child as React.ReactElement<{ value?: string; children?: React.ReactNode; disabled?: boolean }>;
    if (el.type === SelectItem) {
      out.push({ value: String(el.props.value ?? ''), children: el.props.children, disabled: el.props.disabled });
      return;
    }
    if (el.props?.children) collectItems(el.props.children, out);
  });
  return out;
}

interface SelectProps
  extends Omit<React.SelectHTMLAttributes<HTMLSelectElement>, 'onChange' | 'value'> {
  value?: string;
  onValueChange?: (value: string) => void;
  placeholder?: string;
}

export const Select = React.forwardRef<HTMLSelectElement, SelectProps>(
  ({ value = '', onValueChange, children, className = '', placeholder, ...props }, ref) => {
    const items = collectItems(children);
    return (
      <select
        ref={ref}
        className={className}
        value={value}
        onChange={(e) => onValueChange?.(e.target.value)}
        {...props}
      >
        {placeholder && value === '' && (
          <option value="" disabled>
            {placeholder}
          </option>
        )}
        {items.map((item, i) => (
          <option key={`${item.value}-${i}`} value={item.value} disabled={item.disabled}>
            {item.children}
          </option>
        ))}
      </select>
    );
  }
);
Select.displayName = 'Select';

// Structural helpers: they exist for API compatibility and render nothing.
export const SelectTrigger: React.FC<{ children?: React.ReactNode }> = () => null;
export const SelectContent: React.FC<{ children?: React.ReactNode }> = () => null;
export const SelectValue: React.FC<{ placeholder?: string }> = () => null;

export { SelectItem };
