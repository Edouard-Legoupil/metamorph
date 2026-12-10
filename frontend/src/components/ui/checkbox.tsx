import * as React from 'react';

export interface CheckboxProps
  extends Omit<React.InputHTMLAttributes<HTMLInputElement>, 'onChange'> {
  /** Radix-style callback; kept so call sites do not have to branch on which
   *  checkbox implementation is behind them. The native change event is the
   *  source of truth. */
  onCheckedChange?: (checked: boolean) => void;
}

export const Checkbox = React.forwardRef<HTMLInputElement, CheckboxProps>(
  ({ className = '', onCheckedChange, ...props }, ref) => (
    <input
      ref={ref}
      type="checkbox"
      className={className}
      style={{ width: '1.25rem', height: '1.25rem', minHeight: 0, padding: 0, accentColor: 'var(--color-brand)' }}
      onChange={(event) => onCheckedChange?.(event.target.checked)}
      {...props}
    />
  )
);
Checkbox.displayName = 'Checkbox';
