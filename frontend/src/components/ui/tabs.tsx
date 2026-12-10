import * as React from 'react';

/**
 * Controlled/uncontrolled tabs. The previous version was presentational only
 * (no state), so clicking a trigger changed nothing and every TabsContent
 * rendered at once. This wires value/onValueChange with a context so the
 * existing <Tabs value={x} onValueChange={setX}><TabsTrigger value={v}>
 * <TabsContent value={v}> call sites behave as intended.
 */

interface TabsCtx {
  value: string;
  setValue: (v: string) => void;
}

const Ctx = React.createContext<TabsCtx | null>(null);

interface TabsProps extends React.HTMLAttributes<HTMLDivElement> {
  value?: string;
  defaultValue?: string;
  onValueChange?: (value: string) => void;
}

export const Tabs: React.FC<TabsProps> = ({
  value,
  defaultValue = '',
  onValueChange,
  children,
  ...props
}) => {
  const [internal, setInternal] = React.useState(defaultValue);
  const current = value !== undefined ? value : internal;
  const setValue = (v: string) => {
    if (value === undefined) setInternal(v);
    onValueChange?.(v);
  };
  return (
    <Ctx.Provider value={{ value: current, setValue }}>
      <div {...props}>{children}</div>
    </Ctx.Provider>
  );
};

export const TabsList = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className = '', ...props }, ref) => (
    <div ref={ref} role="tablist" className={`ds-tabs ${className}`} {...props} />
  )
);
TabsList.displayName = 'TabsList';

interface TabsTriggerProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  value: string;
}

export const TabsTrigger = React.forwardRef<HTMLButtonElement, TabsTriggerProps>(
  ({ className = '', value, children, ...props }, ref) => {
    const ctx = React.useContext(Ctx);
    const selected = ctx?.value === value;
    return (
      <button
        ref={ref}
        type="button"
        role="tab"
        aria-selected={selected}
        className={`ds-tab ${className}`}
        onClick={() => ctx?.setValue(value)}
        {...props}
      >
        {children}
      </button>
    );
  }
);
TabsTrigger.displayName = 'TabsTrigger';

interface TabsContentProps extends React.HTMLAttributes<HTMLDivElement> {
  value: string;
}

export const TabsContent = React.forwardRef<HTMLDivElement, TabsContentProps>(
  ({ className = '', value, children, ...props }, ref) => {
    const ctx = React.useContext(Ctx);
    // Uncontrolled with no match falls back to showing content only when no
    // context is present (standalone usage).
    if (ctx && ctx.value !== value) return null;
    return (
      <div ref={ref} role="tabpanel" style={{ paddingTop: 'var(--space-3)' }} className={className} {...props}>
        {children}
      </div>
    );
  }
);
TabsContent.displayName = 'TabsContent';
