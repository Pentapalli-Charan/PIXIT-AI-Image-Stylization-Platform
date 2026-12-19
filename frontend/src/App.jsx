import { BrowserRouter, Routes, Route } from 'react-router-dom';
import { Navbar, AuthModal, ProtectedRoute } from './components';
import { Landing, Workspace, CommunityGallery, UserHistory, UserProfile, Pricing, Checkout, PaymentSuccess, PaymentFailed, FilterMarketplace } from './pages';
import { useAuth } from './context/AuthContext';

function App() {
  const { isAuthModalOpen } = useAuth();

  return (
    <BrowserRouter>
      <div className="min-h-screen relative overflow-hidden bg-[var(--bg-color)] text-[var(--text-color)] flex flex-col justify-between transition-colors duration-300">
        {/* Soft Ambient Aurora & Subtle Dot Pattern */}
        <div
          className="fixed inset-0 pointer-events-none z-[-1]"
          style={{
            backgroundImage: `
              radial-gradient(circle at 15% 10%, rgba(129, 140, 248, 0.14), transparent 40%),
              radial-gradient(circle at 85% 20%, rgba(244, 114, 182, 0.10), transparent 38%),
              radial-gradient(circle at 50% 90%, rgba(56, 189, 248, 0.08), transparent 45%),
              radial-gradient(var(--dot-color) 1px, transparent 1px)
            `,
            backgroundSize: '100% 100%, 100% 100%, 100% 100%, 28px 28px'
          }}
        />

        <div>
          <Navbar />
          
          <main className="pt-28 max-w-7xl mx-auto px-4 w-full">
            <Routes>
              <Route path="/" element={<Landing />} />
              <Route path="/workspace" element={<Workspace />} />
              <Route path="/marketplace" element={<FilterMarketplace />} />
              <Route path="/gallery" element={<CommunityGallery />} />
              <Route path="/pricing" element={<Pricing />} />
              <Route path="/checkout" element={
                <ProtectedRoute>
                  <Checkout />
                </ProtectedRoute>
              } />
              <Route path="/payment-success" element={
                <ProtectedRoute>
                  <PaymentSuccess />
                </ProtectedRoute>
              } />
              <Route path="/payment-failed" element={
                <ProtectedRoute>
                  <PaymentFailed />
                </ProtectedRoute>
              } />
              <Route path="/history" element={
                <ProtectedRoute>
                  <UserHistory />
                </ProtectedRoute>
              } />
              <Route path="/profile" element={
                <ProtectedRoute>
                  <UserProfile />
                </ProtectedRoute>
              } />
              <Route path="*" element={<Landing />} />
            </Routes>
          </main>
        </div>


        {isAuthModalOpen && (
          <AuthModal />
        )}
      </div>
    </BrowserRouter>
  );
}

export default App;
