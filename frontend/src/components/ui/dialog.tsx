import * as React from 'react';

/**
 * Accessible modal with real open state. The previous stub ignored the `open`
 * prop and rendered DialogContent unconditionally; with the design-system
 * overlay now actually styled, that would have covered every page. Pages use
 *   <Dialog open={x} onOpenChange={setX}> ... <DialogContent> ...
 * so honour both controlled and uncontrolled use, close on Escape and on
 * backdrop click, and render content only while open.
 */

interface DialogCtx {
  open: boolean;
  setOpen: (open: boolean) => void;
}

const Ctx = React.createContext<DialogCtx | null>(null);

interface DialogProps extends React.HTMLAttributes<HTMLDivElement> {
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}

export const Dialog: React.FC<DialogProps> = ({ open, onOpenChange, children, ...props }) => {
  const [internal, setInternal] = React.useState(false);
  const isOpen = open !== undefined ? open : internal;
  const setOpen = (next: boolean) => {
    if (open === undefined) setInternal(next);
    onOpenChange?.(next);
  };
  return (
    <Ctx.Provider value={{ open: isOpen, setOpen }}>
      <div {...props}>{children}</div>
    </Ctx.Provider>
  );
};
Dialog.displayName = 'Dialog';

interface DialogTriggerProps extends React.HTMLAttributes<HTMLDivElement> {
  asChild?: boolean;
}

export const DialogTrigger = React.forwardRef<HTMLDivElement, DialogTriggerProps>(
  ({ className = '', asChild = false, children, onClick, ...props }, ref) => {
    const ctx = React.useContext(Ctx);
    const open = (e: React.MouseEvent) => {
      onClick?.(e as React.MouseEvent<HTMLDivElement>);
      ctx?.setOpen(true);
    };
    if (asChild && React.isValidElement(children)) {
      const child = children as React.ReactElement<{ onClick?: (e: React.MouseEvent) => void }>;
      return React.cloneElement(child, {
        onClick: (e: React.MouseEvent) => {
          child.props.onClick?.(e);
          open(e);
        },
      });
    }
    return (
      <div ref={ref} className={className} onClick={open} {...props}>
        {children}
      </div>
    );
  }
);
DialogTrigger.displayName = 'DialogTrigger';

export const DialogContent = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className = '', children, ...props }, ref) => {
    const ctx = React.useContext(Ctx);
    React.useEffect(() => {
      if (!ctx?.open) return;
      const onKey = (e: KeyboardEvent) => {
        if (e.key === 'Escape') ctx.setOpen(false);
      };
      document.addEventListener('keydown', onKey);
      return () => document.removeEventListener('keydown', onKey);
    }, [ctx]);

    if (!ctx?.open) return null;
    return (
      <div
        className="ds-overlay"
        role="presentation"
        onClick={(e) => {
          if (e.target === e.currentTarget) ctx.setOpen(false);
        }}
      >
        <div ref={ref} className={`ds-modal ${className}`} role="dialog" aria-modal="true" {...props}>
          {children}
        </div>
      </div>
    );
  }
);
DialogContent.displayName = 'DialogContent';

export const DialogTitle = React.forwardRef<HTMLHeadingElement, React.HTMLAttributes<HTMLHeadingElement>>(
  ({ className = '', ...props }, ref) => <h2 ref={ref} className={className} {...props} />
);
DialogTitle.displayName = 'DialogTitle';

export const DialogDescription = React.forwardRef<HTMLParagraphElement, React.HTMLAttributes<HTMLParagraphElement>>(
  ({ className = '', ...props }, ref) => (
    <p ref={ref} style={{ color: 'var(--color-text-secondary)' }} className={className} {...props} />
  )
);
DialogDescription.displayName = 'DialogDescription';

export const DialogHeader = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className = '', ...props }, ref) => (
    <div ref={ref} style={{ marginBottom: 'var(--space-3)' }} className={className} {...props} />
  )
);
DialogHeader.displayName = 'DialogHeader';

export const DialogFooter = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className = '', ...props }, ref) => (
    <div
      ref={ref}
      style={{ marginTop: 'var(--space-4)', display: 'flex', gap: 'var(--space-3)', flexWrap: 'wrap', justifyContent: 'flex-end' }}
      className={className}
      {...props}
    />
  )
);
DialogFooter.displayName = 'DialogFooter';
