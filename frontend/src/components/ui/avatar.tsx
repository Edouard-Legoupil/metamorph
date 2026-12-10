import * as React from 'react';

export const Avatar = React.forwardRef<HTMLSpanElement, React.HTMLAttributes<HTMLSpanElement>>(
  ({ className = '', ...props }, ref) => (
    <span
      ref={ref}
      className={className}
      style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'center', width: '2.25rem', height: '2.25rem', overflow: 'hidden', border: 'var(--border-width) solid var(--color-border)', background: 'var(--color-surface)' }}
      {...props}
    />
  )
);
Avatar.displayName = 'Avatar';

export const AvatarImage = React.forwardRef<HTMLImageElement, React.ImgHTMLAttributes<HTMLImageElement>>(
  ({ className = '', ...props }, ref) => <img ref={ref} className={className} style={{ width: '100%', height: '100%', objectFit: 'cover' }} {...props} />
);
AvatarImage.displayName = 'AvatarImage';

export const AvatarFallback = React.forwardRef<HTMLSpanElement, React.HTMLAttributes<HTMLSpanElement>>(
  ({ className = '', ...props }, ref) => (
    <span ref={ref} className={className} style={{ fontSize: 'var(--text-caption)', fontWeight: 'var(--font-weight-semibold)' }} {...props} />
  )
);
AvatarFallback.displayName = 'AvatarFallback';
