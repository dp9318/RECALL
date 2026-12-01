import { forwardRef } from 'react';

export type BadgeVariant = 'default' | 'success' | 'warning' | 'error' | 'info' | 'outline' | 'primary';
export type BadgeSize = 'sm' | 'md' | 'lg';

interface BadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  variant?: BadgeVariant;
  size?: BadgeSize;
}

const variants: Record<BadgeVariant, string> = {
  default: 'bg-surface-hover text-text-secondary border border-border',
  success: 'bg-zinc-900 text-green-400 border border-green-700',
  warning: 'bg-zinc-900 text-yellow-400 border border-yellow-700',
  error: 'bg-zinc-900 text-red-400 border border-red-700',
  info: 'bg-zinc-900 text-zinc-200 border border-zinc-600',
  primary: 'bg-zinc-800 text-white border border-zinc-600',
  outline: 'border border-border text-text-secondary bg-surface',
};

const sizes: Record<BadgeSize, string> = {
  sm: 'px-2 py-0.5 text-xs font-medium',
  md: 'px-2.5 py-1 text-xs font-semibold',
  lg: 'px-3 py-1.5 text-sm font-semibold',
};

export const Badge = forwardRef<HTMLSpanElement, BadgeProps>(
  ({ className = '', variant = 'default', size = 'md', children, ...props }, ref) => {
    return (
      <span
        ref={ref}
        className={`
          inline-flex items-center font-medium rounded-full
          ${variants[variant]} ${sizes[size]} ${className}
        `}
        {...props}
      >
        {children}
      </span>
    );
  }
);

Badge.displayName = 'Badge';