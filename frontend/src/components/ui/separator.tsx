import * as React from 'react';

interface SeparatorProps extends React.HTMLAttributes<HTMLDivElement> {
  orientation?: 'horizontal' | 'vertical';
}

export const Separator = React.forwardRef<HTMLDivElement, SeparatorProps>(
  ({ className = '', orientation = 'horizontal', ...props }, ref) => (
    <div
      ref={ref}
      role="separator"
      aria-orientation={orientation}
      className={className}
      style={
        orientation === 'vertical'
          ? { width: 1, alignSelf: 'stretch', background: 'var(--color-border)' }
          : { height: 1, width: '100%', background: 'var(--color-border)', margin: 'var(--space-3) 0' }
      }
      {...props}
    />
  )
);
Separator.displayName = 'Separator';
