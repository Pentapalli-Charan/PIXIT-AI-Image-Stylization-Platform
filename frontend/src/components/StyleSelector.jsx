import { useState } from 'react';

const CATEGORIES = {
  Artistic: [
    { id: 'cartoon', label: '🎨 Cartoon', desc: 'Crisp borders & flat colors' },
    { id: 'anime', label: '🌸 Anime', desc: 'Soft shading & vibrant tones' },
    { id: 'pencil', label: '✏️ Pencil Sketch', desc: 'Classic black & white drawing' },
    { id: 'watercolor', label: '💧 Watercolor', desc: 'Artistic pigment bleeds' },
    { id: 'oil', label: '🖌️ Oil Painting', desc: 'Thick canvas oil textures' }
  ],
  Styling: [
    { id: 'cyberpunk', label: '🏙️ Cyberpunk', desc: 'Vibrant neon teal & pink grading' },
    { id: 'pixar', label: '🧸 Pixar Clay', desc: 'Claymation smoothing & highlights' },
    { id: 'vintage', label: '🎞️ Vintage Film', desc: 'Sepia tone & vignette shadow' },
    { id: 'cinematic', label: '🎬 Cinematic', desc: 'Dramatic shadows & high contrast' },
    { id: 'neon', label: '⚡ Glowing Edges', desc: 'Bright glowing contour outline' },
    { id: 'background_removal', label: '✂️ BG Remove', desc: 'Subject cutout transparent PNG' }
  ],
  Enhance: [
    { id: 'enhance', label: '⚡ HD Enhance', desc: 'Denoise, sharpen & boost lighting' },
    { id: 'sharpen', label: '🎯 Sharp Detail', desc: 'High frequency edge sharpening' },
    { id: 'denoise', label: '🧹 Clean Denoise', desc: 'Low light sensor noise cleanup' },
    { id: 'upscale', label: '🔎 Lanczos 2x', desc: 'Double dimensions interpolation' },
    { id: 'face_enhance', label: '👩 Face Smooth', desc: 'Bilateral portrait skin smooth' }
  ]
};

const getCategoryForStyle = (styleId) => {
  for (const [cat, items] of Object.entries(CATEGORIES)) {
    if (items.some((item) => item.id === styleId)) return cat;
  }
  return 'Artistic';
};

const StyleSelector = ({ style, setStyle, isProcessing }) => {
  const [activeTab, setActiveTab] = useState(() => getCategoryForStyle(style));
  const currentList = CATEGORIES[activeTab] || CATEGORIES.Artistic;

  return (
    <div className="w-full flex flex-col gap-3 select-none">
      {/* Category Tabs */}
      <div className="grid grid-cols-3 gap-1.5 p-1 rounded-xl bg-black/40 border border-white/10">
        {Object.keys(CATEGORIES).map((catName) => (
          <button
            key={catName}
            type="button"
            onClick={() => setActiveTab(catName)}
            className={`py-1.5 px-2 rounded-lg text-[11px] font-bold uppercase tracking-wider transition cursor-pointer ${
              activeTab === catName
                ? 'bg-[var(--pixit-primary)] text-white shadow-sm btn-primary-solid'
                : 'text-gray-400 hover:text-white'
            }`}
          >
            {catName}
          </button>
        ))}
      </div>

      {/* Compact 2-column Filter Grid */}
      <div className="grid grid-cols-2 gap-2">
        {currentList.map((s) => {
          const isSelected = style === s.id;
          return (
            <button
              key={s.id}
              type="button"
              onClick={() => setStyle(s.id)}
              disabled={isProcessing}
              className={`flex flex-col text-left px-3 py-2.5 rounded-xl border transition cursor-pointer select-none ${
                isSelected
                  ? 'bg-[var(--pixit-primary)] text-white border-[var(--pixit-primary)] shadow-[0_6px_18px_rgba(99,102,241,0.28)] btn-primary-solid'
                  : 'bg-black/40 border-white/10 hover:border-[var(--pixit-primary)]/40 text-gray-300 hover:text-white'
              }`}
            >
              <span className={`font-bold text-xs mb-0.5 ${isSelected ? 'text-white btn-primary-solid' : ''}`}>
                {s.label}
              </span>
              <span className={`text-[10px] line-clamp-1 leading-snug ${isSelected ? 'text-white/85 font-medium btn-primary-solid' : 'text-gray-500'}`}>
                {s.desc}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
};

export default StyleSelector;
