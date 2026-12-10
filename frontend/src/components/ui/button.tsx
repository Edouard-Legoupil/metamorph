import * as React from 'react';

type Variant = 'default' | 'destructive' | 'outline' | 'secondary' | 'ghost' | 'link';
type Size = 'default' | 'sm' | 'lg' | 'icon';

interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  size?: Size;
  /** Render the child element instead of a <button> (e.g. wrap a <Link>). */
  asChild?: boolean;
}

const VARIANTS: Record<Variant, string> = {
  default: 'ds-btn--primary',
  destructive: 'ds-btn--danger',
  outline: 'ds-btn--secondary',
  secondary: 'ds-btn--secondary',
  ghost: 'ds-btn--ghost',
  link: 'ds-btn--ghost',
};

const SIZES: Record<Size, string> = {
  default: '',
  sm: 'ds-btn--sm',
  lg: 'ds-btn--lg',
  icon: 'ds-btn--sm',
};

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className = '', variant = 'default', size = 'default', asChild = false, children, ...props }, ref) => {
    const cls = `ds-btn ${VARIANTS[variant]} ${SIZES[size]} ${className}`;
    if (asChild && React.isValidElement(children)) {
      const child = children as React.ReactElement<{ className?: string }>;
      return React.cloneElement(child, { className: `${cls} ${child.props.className ?? ''}`.trim() });
    }
    return <button ref={ref} className={cls} {...props}>{children}</button>;
  }
);
Button.displayName = 'Button';
