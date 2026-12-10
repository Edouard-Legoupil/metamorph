import * as React from 'react';

type Variant = 'default' | 'secondary' | 'destructive' | 'outline' | 'success' | 'warning' | 'info';

interface BadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  variant?: Variant;
}

const VARIANTS: Record<Variant, string> = {
  default: '',
  secondary: '',
  outline: '',
  success: 'ds-badge--success',
  warning: 'ds-badge--warning',
  destructive: 'ds-badge--danger',
  info: 'ds-badge--info',
};

export const Badge = React.forwardRef<HTMLSpanElement, BadgeProps>(
  ({ className = '', variant = 'default', ...props }, ref) => (
    <span ref={ref} className={`ds-badge ${VARIANTS[variant]} ${className}`} {...props} />
  )
);
Badge.displayName = 'Badge';
