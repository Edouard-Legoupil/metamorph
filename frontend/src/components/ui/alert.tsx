import * as React from 'react';

type Variant = 'default' | 'destructive' | 'success' | 'warning' | 'info';

interface AlertProps extends React.HTMLAttributes<HTMLDivElement> {
  variant?: Variant;
}

const VARIANTS: Record<Variant, string> = {
  default: 'ds-alert--info',
  destructive: 'ds-alert--danger',
  success: 'ds-alert--success',
  warning: 'ds-alert--warning',
  info: 'ds-alert--info',
};

export const Alert = React.forwardRef<HTMLDivElement, AlertProps>(
  ({ className = '', variant = 'default', ...props }, ref) => (
    <div ref={ref} role="alert" className={`ds-alert ${VARIANTS[variant]} ${className}`} {...props} />
  )
);
Alert.displayName = 'Alert';

export const AlertTitle = React.forwardRef<HTMLHeadingElement, React.HTMLAttributes<HTMLHeadingElement>>(
  ({ className = '', ...props }, ref) => <h5 ref={ref} className={`ds-alert__title ${className}`} {...props} />
);
AlertTitle.displayName = 'AlertTitle';

export const AlertDescription = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className = '', ...props }, ref) => <div ref={ref} className={`ds-alert__body ${className}`} {...props} />
);
AlertDescription.displayName = 'AlertDescription';
