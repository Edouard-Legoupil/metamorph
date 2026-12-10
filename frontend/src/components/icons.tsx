import * as React from 'react';

/**
 * Font Awesome icon components (spec §8: icons come strictly from Font Awesome).
 *
 * The codebase previously imported ~45 names from `lucide-react`. This module
 * re-exports the same component names, each rendering a Font Awesome solid
 * glyph, so call sites keep `<Plus className="mr-2 h-4 w-4" />` while the icon
 * source is Font Awesome. Import from "@/components/icons" instead of
 * "lucide-react".
 *
 * fa-sharp is Font Awesome Pro; only the free solid set is available here, so
 * these use `fa-solid`. Icons are aria-hidden by default (decorative); pass
 * aria-label + role="img" where an icon carries meaning on its own.
 */

type IconProps = React.HTMLAttributes<HTMLElement> & { size?: number | string };

function make(glyph: string, extra = '') {
  const C = React.forwardRef<HTMLElement, IconProps>(({ className = '', size, ...props }, ref) => {
    const style = size ? { ...(props.style || {}) } : props.style;
    return (
      <i
        ref={ref as React.Ref<HTMLElement>}
        aria-hidden={props['aria-label'] ? undefined : true}
        className={`fa-solid ${glyph} ${extra} ${className}`.trim()}
        style={size ? { fontSize: typeof size === 'number' ? `${size}px` : size, ...style } : style}
        {...props}
      />
    );
  });
  C.displayName = `Icon(${glyph})`;
  return C;
}

export const AlertTriangle = make('fa-triangle-exclamation');
export const ArrowLeft = make('fa-arrow-left');
export const ArrowUp = make('fa-arrow-up');
export const Calendar = make('fa-calendar-days');
export const Check = make('fa-check');
export const CheckCircle = make('fa-circle-check');
export const CheckSquare = make('fa-square-check');
export const Clock = make('fa-clock');
export const Crown = make('fa-crown');
export const Database = make('fa-database');
export const Edit = make('fa-pen');
export const Edit2 = make('fa-pen');
export const Eye = make('fa-eye');
export const EyeOff = make('fa-eye-slash');
export const FileText = make('fa-file-lines');
export const Filter = make('fa-filter');
export const GitMerge = make('fa-code-merge');
export const Hash = make('fa-hashtag');
export const Info = make('fa-circle-info');
export const Layers = make('fa-layer-group');
export const Loader2 = make('fa-spinner', 'fa-spin');
export const Mail = make('fa-envelope');
export const MessageCircle = make('fa-comment');
export const MessageSquare = make('fa-comment-dots');
export const Palette = make('fa-palette');
export const PlayCircle = make('fa-circle-play');
export const Plus = make('fa-plus');
export const Search = make('fa-magnifying-glass');
export const Server = make('fa-server');
export const Settings = make('fa-gear');
export const Shield = make('fa-shield-halved');
export const SlidersHorizontal = make('fa-sliders');
export const Square = make('fa-square');
export const StopCircle = make('fa-circle-stop');
export const Tag = make('fa-tag');
export const ThumbsDown = make('fa-thumbs-down');
export const ThumbsUp = make('fa-thumbs-up');
export const Trash2 = make('fa-trash');
export const TrendingUp = make('fa-arrow-trend-up');
export const Type = make('fa-font');
export const User = make('fa-user');
export const UserPlus = make('fa-user-plus');
export const Users = make('fa-users');
export const X = make('fa-xmark');
