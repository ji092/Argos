import React, { useState, useEffect } from 'react';
import { subscribeToAlerts } from '../utils/socket';

// 타입 = "무엇이 감지됐는지" (아이콘/한국어 라벨만 담당)
const TYPE_CONFIG = {
  fire:            { text: '화재 감지' },
  smoke:           { text: '연기 감지' },
  danger_stopped:  { text: '위험 정차' },
  wrong_way:       { text: '이상주행 감지' },
  stopped_vehicle: { text: '차량 정차' },
  congestion:      { text: '차량정체 감지' },
};
const UNKNOWN_TYPE_CONFIG = { text: '이상 감지' };

// 심각도 = 시각 강도 / 유지시간 / 정렬 순서 (payload.severity 기준)
// dismissAfter: null 이면 자동 소멸 없음 (운영자가 직접 닫을 때까지 유지)
const SEVERITY_CONFIG = {
  emergency: { rank: 0, bg: 'rgba(239,68,68,0.97)', border: '#ef4444', borderWidth: 2, dismissAfter: null,   pulse: true },
  critical:  { rank: 1, bg: 'rgba(194,88,17,0.95)', border: '#f97316', borderWidth: 2, dismissAfter: 100000, pulse: false },
  warning:   { rank: 2, bg: 'rgba(180,115,0,0.95)', border: '#f59e0b', borderWidth: 1, dismissAfter: 50000,  pulse: false },
  info:      { rank: 3, bg: 'rgba(51,65,85,0.95)',  border: '#64748b', borderWidth: 1, dismissAfter: 50000,  pulse: false },
};
const DEFAULT_SEVERITY = 'warning';  // severity 없는 구/미지 payload 방어 (백엔드 기본값과 동일)

export default function ToastNotification() {
  const [toasts, setToasts] = useState([]);

  useEffect(() => {
    const unsubscribe = subscribeToAlerts((alertData) => {
      const id = Date.now() + Math.random();  // 같은 폴링의 동시 알림(화재+차량) id 충돌 방지
      const severity = SEVERITY_CONFIG[alertData.severity] ? alertData.severity : DEFAULT_SEVERITY;

      setToasts(prev => {
        const next = [...prev, { ...alertData, severity, id }];
        // emergency는 개수 제한으로 밀려나지 않게 항상 유지, 나머지만 최근 4개로 제한
        const emergencies = next.filter(t => t.severity === 'emergency');
        const others = next.filter(t => t.severity !== 'emergency').slice(-4);
        return [...emergencies, ...others];
      });

      const { dismissAfter } = SEVERITY_CONFIG[severity];
      if (dismissAfter) {
        setTimeout(() => {
          setToasts(prev => prev.filter(t => t.id !== id));
        }, dismissAfter);
      }
    });
    return unsubscribe;
  }, []);

  const dismiss = (id) => setToasts(prev => prev.filter(t => t.id !== id));

  if (toasts.length === 0) return null;

  return (
    <div style={{
      position: 'fixed',
      top: '80px',
      right: '20px',
      zIndex: 9999,
      display: 'flex',
      flexDirection: 'column',
      gap: '10px',
      pointerEvents: 'none',
    }}>
      {[...toasts]
        .sort((a, b) => {
          const ra = (SEVERITY_CONFIG[a.severity] || SEVERITY_CONFIG[DEFAULT_SEVERITY]).rank;
          const rb = (SEVERITY_CONFIG[b.severity] || SEVERITY_CONFIG[DEFAULT_SEVERITY]).rank;
          return ra !== rb ? ra - rb : b.id - a.id;  // 심각도 우선, 같으면 최신 우선
        })
        .map(toast => {
        const cfg = TYPE_CONFIG[toast.type] || UNKNOWN_TYPE_CONFIG;
        const sev = SEVERITY_CONFIG[toast.severity] || SEVERITY_CONFIG[DEFAULT_SEVERITY];
        return (
          <div
            key={toast.id}
            className={`animate-slide-in${sev.pulse ? ' toast-pulse' : ''}`}
            style={{
              pointerEvents: 'auto',
              background: sev.bg,
              border: `${sev.borderWidth}px solid ${sev.border}`,
              borderRadius: 'var(--radius-md)',
              padding: '14px 16px',
              minWidth: '280px',
              maxWidth: '340px',
              boxShadow: '0 8px 24px rgba(0,0,0,0.5)',
              backdropFilter: 'blur(8px)',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'flex-start', gap: '10px' }}>
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ fontWeight: 700, color: '#fff', fontSize: '0.9rem', marginBottom: '3px' }}>
                  {cfg.text}
                </div>
                <div style={{ color: 'rgba(255,255,255,0.9)', fontSize: '0.82rem', marginBottom: '4px',
                              overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {toast.cctv_name}
                </div>
                <div style={{ color: 'rgba(255,255,255,0.7)', fontSize: '0.75rem' }}>
                  신뢰도 {(toast.confidence * 100).toFixed(1)}%
                </div>
              </div>

              <button
                onClick={() => dismiss(toast.id)}
                style={{
                  background: 'none', border: 'none',
                  color: 'rgba(255,255,255,0.7)', cursor: 'pointer',
                  fontSize: '1.1rem', lineHeight: 1, flexShrink: 0,
                  padding: '0 2px',
                }}
              >×</button>
            </div>

            {/* 자동 소멸 프로그레스 바 — emergency(수동 닫기 전용)는 표시하지 않음 */}
            {sev.dismissAfter && (
              <div style={{
                marginTop: '10px',
                height: '2px',
                background: 'rgba(255,255,255,0.2)',
                borderRadius: '1px',
                overflow: 'hidden',
              }}>
                <div style={{
                  height: '100%',
                  background: 'rgba(255,255,255,0.7)',
                  borderRadius: '1px',
                  animation: `shrink ${sev.dismissAfter}ms linear forwards`,
                }} />
              </div>
            )}
          </div>
        );
      })}

      <style>{`
        @keyframes shrink {
          from { width: 100%; }
          to   { width: 0%; }
        }
        @keyframes toastPulse {
          0%, 100% { box-shadow: 0 8px 24px rgba(0,0,0,0.5); }
          50%      { box-shadow: 0 8px 24px rgba(0,0,0,0.5), 0 0 14px 3px rgba(239,68,68,0.65); }
        }
        .toast-pulse {
          animation: toastPulse 1.6s ease-in-out infinite;
        }
      `}</style>
    </div>
  );
}
