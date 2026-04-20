"use client";

import dynamic from 'next/dynamic';
import { useSwarmStore } from '@/store/useSwarmStore';
import { Bot, Maximize } from 'lucide-react';
import AICommanderModal from '@/components/AICommanderModal';

const LiveMap = dynamic(() => import('@/components/LiveMap'), { ssr: false });

export default function ViewportManager() {
    const { viewMode, setViewMode, orchestratorHistory } = useSwarmStore();

    return (
        <>
            {/* TPP viewport stays mounted so map state survives mode switches. */}
            <div
                className={`w-full h-full absolute inset-0 transition-opacity duration-300 ${
                    viewMode === 'AI_COMMANDER' ? 'opacity-0 pointer-events-none' : 'opacity-100'
                }`}
                aria-hidden={viewMode === 'AI_COMMANDER'}
            >
                <div className="absolute inset-0 bg-blue-50">
                    <LiveMap />
                </div>
            </div>

            {/* View Mode Toggle Controls */}
            <div className="fixed top-6 right-[400px] z-[100] pointer-events-auto flex items-center gap-1 bg-white/30 backdrop-blur-md rounded-lg p-1 border border-slate-200/40 shadow-sm">
                <button
                    onClick={() => setViewMode('TPP')}
                    className={`flex items-center gap-2 px-3 py-1.5 rounded-md text-[11px] font-bold tracking-wide transition-colors ${
                        viewMode === 'TPP'
                            ? 'bg-blue-600 text-white shadow-sm'
                            : 'text-slate-600 hover:bg-white/40'
                    }`}
                >
                    <Maximize className="w-3.5 h-3.5" />
                    TPP VIEW
                </button>
                <button
                    onClick={() => setViewMode('AI_COMMANDER')}
                    className={`flex items-center gap-2 px-3 py-1.5 rounded-md text-[11px] font-bold tracking-wide transition-colors ${
                        viewMode === 'AI_COMMANDER'
                            ? 'bg-blue-600 text-white shadow-sm'
                            : 'text-slate-600 hover:bg-white/40'
                    }`}
                >
                    <Bot className="w-3.5 h-3.5" />
                    AI COMMANDER
                </button>
            </div>

            <AICommanderModal
                isOpen={viewMode === 'AI_COMMANDER'}
                onClose={() => setViewMode('TPP')}
                orchestratorHistory={orchestratorHistory}
            />
        </>
    );
}
