import * as React from 'react';

export const Slider = React.forwardRef<HTMLInputElement, React.InputHTMLAttributes<HTMLInputElement>>(
  ({ className = '', ...props }, ref) => (
    <input ref={ref} type="range" className={className} style={{ minHeight: 'var(--control-height)', accentColor: 'var(--color-brand)' }} {...props} />
  )
);
Slider.displayName = 'Slider';
