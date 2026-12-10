import * as React from 'react';

export const Input = React.forwardRef<HTMLInputElement, React.InputHTMLAttributes<HTMLInputElement>>(
  ({ className = '', type = 'text', ...props }, ref) => (
    <input type={type} ref={ref} className={className} {...props} />
  )
);
Input.displayName = 'Input';
