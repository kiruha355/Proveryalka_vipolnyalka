import type { ReactNode, SVGProps } from "react";

type IconProps = { size?: number } & Omit<SVGProps<SVGSVGElement>, "children">;

function make(paths: ReactNode) {
  return function Icon({ size = 18, ...rest }: IconProps) {
    return (
      <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={1.6}
        strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false" {...rest}>
        {paths}
      </svg>
    );
  };
}

export const Menu = make(<><rect x="2.5" y="4.25" width="19" height="15.5" rx="3.5" /><path d="M9 5v14M5.5 8h.6m-.6 3h.6" /></>);
export const Chat = make(<path d="M21 11.4c0 4.3-4 7.7-9 7.7-1.1 0-2.2-.15-3.15-.45L4 20.5l1.35-4.1A7.2 7.2 0 0 1 3 11.4c0-4.25 4-7.7 9-7.7s9 3.45 9 7.7Z" />);
export const Plus = make(<><path d="M12 5v14" /><path d="M5 12h14" /></>);
export const Search = make(<><circle cx="11" cy="11" r="6" /><path d="m20 20-4.5-4.5" /></>);
export const Trash = make(<path d="M4 6h16M9 6V4h6v2M6 6l1 14h10l1-14M10 10v6m4-6v6" />);
export const Send = make(<path strokeWidth="2.3" d="M12 20V4m-7 7 7-7 7 7" />);
export const Play = make(<path d="M8 5.5v13l10-6.5-10-6.5z" />);
export const Stop = make(<rect x="7" y="7" width="10" height="10" rx="1.5" />);
export const Chevron = make(<path d="m7 10 5 5 5-5" />);
export const ChevronLeft = make(<path d="m14 7-5 5 5 5" />);
export const ChevronRight = make(<path d="m10 7 5 5-5 5" />);
export const Close = make(<><path d="M6 6l12 12" /><path d="M18 6 6 18" /></>);
export const Check = make(<path d="m5 12.5 4.5 4.5L19 7.5" />);
export const Alert = make(<><circle cx="12" cy="12" r="8.5" /><path d="M12 7.5v5.5" /><path d="M12 16.3v.2" /></>);
export const Info = make(<><circle cx="12" cy="12" r="8.5" /><path d="M12 11v5.5" /><path d="M12 7.7v.2" /></>);
export const Reset = make(<><path d="M5 12a7 7 0 1 0 2.1-5" /><path d="M5 4.5V8h3.5" /></>);
export const Doc = make(<><path d="M7 3.5h7l4 4V20a.5.5 0 0 1-.5.5h-10A.5.5 0 0 1 7 20V3.5z" /><path d="M14 3.5V8h4" /><path d="M9.5 12h5" /><path d="M9.5 15.5h5" /></>);
export const Table = make(<><rect x="4" y="5" width="16" height="14" rx="1.5" /><path d="M4 10h16" /><path d="M10 10v9" /></>);
export const Shield = make(<><path d="M12 3.5 19 6v5.5c0 4.2-3 7.4-7 9-4-1.6-7-4.8-7-9V6l7-2.5z" /><path d="m9 12 2.2 2.2L15.5 10" /></>);
export const List = make(<><path d="M9 7h11" /><path d="M9 12h11" /><path d="M9 17h11" /><path d="M4.5 7h.01" /><path d="M4.5 12h.01" /><path d="M4.5 17h.01" /></>);
export const Paperclip = make(<path d="m20.6 10.1-9 9A5.7 5.7 0 0 1 3.5 11l8.4-8.3a3.8 3.8 0 0 1 5.4 5.4L9 16.4a1.9 1.9 0 1 1-2.7-2.7l7.5-7.5" />);
export const Picture = make(<><rect x="2.5" y="4" width="19" height="16" rx="3.25" /><circle cx="8" cy="9" r="1.5" /><path d="m3 17 5-4 3 2.5 5.5-5.5 5 5" /></>);
export const Plug = make(<><path d="M9 3.5V8" /><path d="M15 3.5V8" /><path d="M7 8h10v3a5 5 0 0 1-10 0V8z" /><path d="M12 16v4.5" /></>);
export const Settings = make(<><path d="M3 7h3m5 0h10M3 17h10m5 0h3"/><circle cx="8.5" cy="7" r="2.5"/><circle cx="15.5" cy="17" r="2.5"/></>);
export const User = make(<><circle cx="12" cy="8" r="3.5" /><path d="M5 20v-2a7 7 0 0 1 14 0v2" /></>);
export const Download = make(<><path d="M12 4v11" /><path d="m7.5 10.5 4.5 4.5 4.5-4.5" /><path d="M5 19.5h14" /></>);
export const Retry = make(<><path d="M19 12a7 7 0 1 1-2.1-5" /><path d="M19 4.5V8h-3.5" /></>);
export const Branch = make(<><circle cx="7" cy="6" r="2" /><circle cx="7" cy="18" r="2" /><circle cx="17" cy="8" r="2" /><path d="M7 8v8" /><path d="M17 10c0 4-10 2-10 6" /></>);
export const Sun = make(<><circle cx="12" cy="12" r="4" /><path d="M12 2.5v2.2M12 19.3v2.2M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6M2.5 12h2.2M19.3 12h2.2M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6" /></>);
export const Moon = make(<path d="M20 14.5A8 8 0 0 1 9.5 4a7.5 7.5 0 1 0 10.5 10.5z" />);
export const Code = make(<><path d="m8 8-4 4 4 4" /><path d="m16 8 4 4-4 4" /><path d="m14 5-4 14" /></>);
