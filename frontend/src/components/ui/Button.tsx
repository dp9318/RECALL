import { forwardRef, isValidElement, cloneElement, type ButtonHTMLAttributes, type ReactElement } from 'react';

interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: 'primary' | 'secondary' | 'outline' | 'ghost' | 'danger';
  size?: 'sm' | 'md' | 'lg';
  asChild?: boolean;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className = '', variant = 'primary', size = 'md', disabled, children, asChild, ...props }, ref) => {
    const baseClasses = 'inline-flex items-center justify-center font-medium rounded-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer select-none';
    
    const variants: Record<NonNullable<ButtonProps['variant']>, string> = {
      primary: 'bg-white text-black hover:bg-zinc-200 focus-visible:ring-white',
      secondary: 'bg-zinc-800 text-white hover:bg-zinc-700 border border-border focus-visible:ring-white',
      outline: 'border border-border bg-surface text-white hover:bg-surface-hover focus-visible:ring-white',
      ghost: 'text-text-secondary hover:text-white hover:bg-surface-hover focus-visible:ring-white',
      danger: 'bg-error text-white hover:bg-red-700 focus-visible:ring-error',
    };
    
    const sizes: Record<NonNullable<ButtonProps['size']>, string> = {
      sm: 'px-3 py-1.5 text-sm gap-1.5',
      md: 'px-4 py-2 text-base gap-2',
      lg: 'px-6 py-3 text-lg gap-2',
    };
    
    const combinedClasses = `${baseClasses} ${variants[variant ?? 'primary']} ${sizes[size ?? 'md']} ${className}`.trim();

    if (asChild && isValidElement(children)) {
      const child = children as ReactElement<{ className?: string }>;
      return cloneElement(child, {
        ...props,
        className: `${combinedClasses} ${child.props.className ?? ''}`.trim(),
      });
    }

    return (
      <button
        ref={ref}
        className={combinedClasses}
        disabled={disabled}
        {...props}
      >
        {children}
      </button>
    );
  }
);

Button.displayName = 'Button';