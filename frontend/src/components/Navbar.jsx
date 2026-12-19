import React from 'react';
import { NavLink, Link, useNavigate } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';
import { Image, History, User as UserIcon, LogOut, Sliders, Menu, X } from 'lucide-react';

const Navbar = () => {
  const { user, setIsAuthModalOpen, logout } = useAuth();
  const navigate = useNavigate();
  const [mobileMenuOpen, setMobileMenuOpen] = React.useState(false);

  const handleLogout = (e) => {
    e.preventDefault();
    logout();
    navigate('/');
  };

  const [theme, setTheme] = React.useState(() => localStorage.getItem('theme') || 'dark');

  React.useEffect(() => {
    if (theme === 'light') {
      document.documentElement.classList.add('light');
    } else {
      document.documentElement.classList.remove('light');
    }
    localStorage.setItem('theme', theme);
  }, [theme]);

  const toggleTheme = () => {
    setTheme(prev => prev === 'dark' ? 'light' : 'dark');
  };

  const linkClass = ({ isActive }) => 
    `text-sm font-bold transition flex items-center gap-2 px-3 py-1.5 rounded-lg select-none ${
      isActive 
        ? 'text-[var(--pixit-primary)] bg-white/5' 
        : 'text-gray-400 hover:text-white hover:bg-white/5'
    }`;

  return (
    <div className="fixed top-0 left-0 w-full z-50 p-2 sm:p-4">
      <div className="max-w-6xl mx-auto flex items-center justify-between bg-[#111115]/80 rounded-2xl px-3 sm:px-6 py-2.5 sm:py-3 border border-slate-800 shadow-[0_8px_30px_rgb(0,0,0,0.5)] backdrop-blur-md">
        
        {/* Logo */}
        <Link to="/" className="flex items-center gap-2 select-none cursor-pointer shrink-0">
          <svg width="74" height="28" viewBox="0 0 105 40" style={{ verticalAlign: 'middle' }}>
              <text x="0" y="32" fontFamily="'Inter', sans-serif" fontWeight="900" fontSize="34" letterSpacing="-3">
                  <tspan fill="var(--pixit-primary)">PIX</tspan><tspan fill="var(--text-color)">IT</tspan>
              </text>
              <circle cx="86" cy="30" r="5" fill="var(--pixit-primary)"/>
          </svg>
        </Link>

        {/* Nav Links */}
        <div className="hidden lg:flex gap-2 items-center">
          <NavLink to="/" className={linkClass}>
            <span>🚀</span> Home
          </NavLink>
          <NavLink to="/marketplace" className={linkClass}>
            <span>🛒</span> Marketplace
          </NavLink>
          <NavLink to="/workspace" className={linkClass}>
            <Sliders className="w-4 h-4" /> Editor
          </NavLink>
          <NavLink to="/gallery" className={linkClass}>
            <Image className="w-4 h-4" /> Community
          </NavLink>
          <NavLink to="/pricing" className={linkClass}>
            <span>💎</span> Pricing
          </NavLink>
          {user && (
            <NavLink to="/history" className={linkClass}>
              <History className="w-4 h-4" /> Saved Library
            </NavLink>
          )}
        </div>

        {/* Actions / Auth States */}
        <div className="flex items-center gap-3">
          <button 
            type="button"
            onClick={toggleTheme}
            className="p-2.5 rounded-xl border border-slate-800 text-gray-400 hover:text-white hover:bg-white/5 transition cursor-pointer flex items-center justify-center"
            aria-label="Toggle Theme"
          >
            {theme === 'dark' ? (
              <svg className="w-4 h-4 text-yellow-400" fill="currentColor" viewBox="0 0 20 20"><path d="M10 12a2 2 0 100-4 2 2 0 000 4z" /><path fillRule="evenodd" d="M10 2a1 1 0 011 1v1a1 1 0 11-2 0V3a1 1 0 011-1zm4 2.293a1 1 0 011.414 0l.707.707a1 1 0 01-1.414 1.414l-.707-.707a1 1 0 010-1.414zm4 4.707a1 1 0 011 1v1a1 1 0 11-2 0V10a1 1 0 011-1zm-2.293 4a1 1 0 010 1.414l-.707.707a1 1 0 01-1.414-1.414l.707-.707a1 1 0 011.414 0zM10 16a1 1 0 011 1v1a1 1 0 11-2 0v-1a1 1 0 011-1zM5.707 14.293a1 1 0 010 1.414l-.707.707a1 1 0 11-1.414-1.414l.707-.707a1 1 0 011.414 0zM2 10a1 1 0 011-1h1a1 1 0 110 2H3a1 1 0 01-1-1zm2.293-5.707a1 1 0 011.414 0l.707.707A1 1 0 115.707 6.414l-.707-.707a1 1 0 010-1.414z" clipRule="evenodd" /></svg>
            ) : (
              <svg className="w-4 h-4 text-indigo-400" fill="currentColor" viewBox="0 0 20 20"><path d="M17.293 13.293A8 8 0 016.707 2.707a8.001 8.001 0 1010.586 10.586z" /></svg>
            )}
          </button>
          
          {user ? (
            <div className="flex items-center gap-3">
              <Link 
                to="/profile"
                className="bg-transparent text-gray-400 font-bold px-3 py-2 hover:text-white transition flex items-center gap-2 cursor-pointer text-sm"
              >
                <UserIcon className="w-4 h-4 text-[var(--pixit-primary)]" /> {user.username}
              </Link>
              <button 
                type="button"
                onClick={handleLogout}
                className="bg-transparent border border-slate-800 text-gray-400 hover:text-white px-4 py-2 rounded-xl font-bold text-xs hover:bg-slate-900 transition cursor-pointer flex items-center gap-1.5"
              >
                <LogOut className="w-3.5 h-3.5" /> Logout
              </button>
            </div>
          ) : (
            <div className="flex items-center gap-2">
              <button 
                type="button"
                onClick={() => setIsAuthModalOpen(true)}
                className="bg-gradient-to-r from-indigo-500 to-violet-500 text-white px-4 py-2 rounded-xl font-bold hover:-translate-y-0.5 hover:shadow-[0_6px_18px_rgba(99,102,241,0.35)] transition cursor-pointer text-xs uppercase whitespace-nowrap btn-primary-solid"
              >
                Login
              </button>
              <Link 
                to="/workspace"
                className="hidden sm:inline-flex bg-slate-900 border border-slate-800 text-white px-4 py-2 rounded-xl font-bold hover:bg-slate-800 transition cursor-pointer text-xs whitespace-nowrap"
              >
                ✨ Try Free
              </Link>
            </div>
          )}

          {/* Mobile / Tablet Menu Toggle */}
          <button
            type="button"
            onClick={() => setMobileMenuOpen(prev => !prev)}
            className="lg:hidden p-2 rounded-xl border border-slate-800 text-gray-400 hover:text-white hover:bg-white/5 transition cursor-pointer"
            aria-label="Toggle Navigation Menu"
          >
            {mobileMenuOpen ? <X className="w-5 h-5" /> : <Menu className="w-5 h-5" />}
          </button>
        </div>
      </div>

      {/* Mobile / Tablet Navigation Drawer */}
      {mobileMenuOpen && (
        <div className="lg:hidden max-w-6xl mx-auto mt-2 bg-[#111115]/95 rounded-2xl p-4 border border-slate-800 shadow-xl backdrop-blur-md flex flex-col gap-2">
          <NavLink to="/" onClick={() => setMobileMenuOpen(false)} className={linkClass}>
            <span>🚀</span> Home
          </NavLink>
          <NavLink to="/marketplace" onClick={() => setMobileMenuOpen(false)} className={linkClass}>
            <span>🛒</span> Marketplace
          </NavLink>
          <NavLink to="/workspace" onClick={() => setMobileMenuOpen(false)} className={linkClass}>
            <Sliders className="w-4 h-4" /> Editor
          </NavLink>
          <NavLink to="/gallery" onClick={() => setMobileMenuOpen(false)} className={linkClass}>
            <Image className="w-4 h-4" /> Community
          </NavLink>
          <NavLink to="/pricing" onClick={() => setMobileMenuOpen(false)} className={linkClass}>
            <span>💎</span> Pricing
          </NavLink>
          {user && (
            <NavLink to="/history" onClick={() => setMobileMenuOpen(false)} className={linkClass}>
              <History className="w-4 h-4" /> Saved Library
            </NavLink>
          )}
        </div>
      )}
    </div>
  );
};

export default Navbar;
