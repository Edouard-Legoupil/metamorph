import * as React from 'react';

export const Skeleton = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className = '', ...props }, ref) => (
    <div ref={ref} aria-hidden="true" className={`ds-skeleton ${className}`} style={{ height: '1rem', minHeight: '1rem' }} {...props} />
  )
);
Skeleton.displayName = 'Skeleton';
