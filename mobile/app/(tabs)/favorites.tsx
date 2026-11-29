import React, { useState } from 'react';
import {
  StyleSheet,
  View,
  Text,
  FlatList,
  TouchableOpacity,
  Image,
  SafeAreaView,
  Modal,
  Pressable,
  TextInput,
  Platform,
  ActivityIndicator,
} from 'react-native';
import { useRouter } from 'expo-router';
import { FeedItem } from '../../types/feed';
import { useFavorites } from '../../context/FavoritesContext';
import { useFeed } from '../../context/FeedContext';
import { formatSaleDateChip } from '../../utils/formatDDay';
import { getSourceBadgeMeta, isOnbidLease } from '../../utils/sourceBadge';
import { markAppNavigation } from '../../utils/browseState';
import { formatEntitlementLabel } from '../../lib/entitlements';

export default function FavoritesScreen() {
  const router = useRouter();
  const { items: allFeedItems } = useFeed();
  const {
    favorites,
    toggleFavorite,
    cloudAvailable,
    authSession,
    entitlementState,
    profileNickname,
    isSyncing,
    signInKakao,
    signInApple,
    sendLoginCode,
    confirmLoginCode,
    signOutAccount,
    syncNow,
    exportSyncCode,
    importSyncCode,
  } = useFavorites();

  // 기기 간 동기화 코드 모달
  const [syncModalVisible, setSyncModalVisible] = useState(false);
  const [syncInput, setSyncInput] = useState('');
  const [syncFeedback, setSyncFeedback] = useState('');

  // 소셜 로그인 안내 문구 (Supabase 미연결 시 '준비 중' 안내)
  const [socialNotice, setSocialNotice] = useState('');

  // 보조 이메일 OTP 로그인 모달 (클라우드 연결 시)
  const [authModalVisible, setAuthModalVisible] = useState(false);
  const [authEmail, setAuthEmail] = useState('');
  const [authOtp, setAuthOtp] = useState('');
  const [otpSent, setOtpSent] = useState(false);
  const [authBusy, setAuthBusy] = useState(false);
  const [authMessage, setAuthMessage] = useState('');

  const handleCopySyncCode = async () => {
    const code = exportSyncCode();
    if (!code) {
      setSyncFeedback('아직 찜한 매물이 없어 동기화 코드를 만들 수 없어요.');
      return;
    }
    if (Platform.OS === 'web' && typeof navigator !== 'undefined' && navigator.clipboard) {
      try {
        await navigator.clipboard.writeText(code);
        setSyncFeedback(`복사 완료! (${favorites.length}건) 다른 기기에서 '코드 불러오기'에 붙여넣으세요.`);
        return;
      } catch {}
    }
    setSyncInput(code);
    setSyncFeedback('아래 코드를 전체 선택해 복사한 뒤 다른 기기에서 불러오세요.');
  };

  const handleImportSyncCode = async () => {
    const res = await importSyncCode(syncInput, allFeedItems);
    if (res.added > 0) {
      setSyncFeedback(`✅ ${res.added}건의 관심 매물을 불러왔어요! (총 ${res.total}건)`);
      setSyncInput('');
    } else {
      setSyncFeedback('새로 추가할 매물이 없거나 유효한 동기화 코드가 아닙니다.');
    }
  };

  const handleSendOtp = async () => {
    setAuthBusy(true);
    setAuthMessage('');
    const res = await sendLoginCode(authEmail);
    setAuthBusy(false);
    if (res.ok) {
      setOtpSent(true);
      setAuthMessage('이메일로 6자리 인증번호를 보냈어요.');
    } else {
      setAuthMessage(res.error || '인증번호 발송에 실패했습니다.');
    }
  };

  const handleVerifyOtp = async () => {
    setAuthBusy(true);
    setAuthMessage('');
    const res = await confirmLoginCode(authEmail, authOtp);
    setAuthBusy(false);
    if (res.ok) {
      setAuthModalVisible(false);
      setOtpSent(false);
      setAuthOtp('');
      setAuthMessage('');
    } else {
      setAuthMessage(res.error || '인증번호 확인에 실패했습니다.');
    }
  };

  const handleSocialLogin = async (provider: 'kakao' | 'apple') => {
    setSocialNotice('');
    if (!cloudAvailable) {
      setSocialNotice('⏳ 준비 중 · Supabase 연결 후 카카오·애플 로그인이 활성화됩니다.');
      return;
    }
    const res = provider === 'kakao' ? await signInKakao() : await signInApple();
    if (!res.ok) {
      setSocialNotice(res.error || '소셜 로그인을 시작하지 못했습니다.');
    }
  };

  const renderSyncHeader = () => {
    const providerLabel =
      authSession?.provider === 'kakao'
        ? '카카오'
        : authSession?.provider === 'apple'
        ? 'Apple'
        : '이메일';
    const displayName = profileNickname || authSession?.nickname || authSession?.email || '이지경매 회원';
    const entLabel = formatEntitlementLabel(entitlementState);

    return (
      <View style={styles.headerBlock}>
        {/* 15단계: 카카오·애플 소셜 로그인 + 이용권 상태 + 기기 간 관심매물 동기화 바 */}
        <View style={styles.syncCard}>
          <View style={styles.syncTopRow}>
            <View style={{ flex: 1 }}>
              <Text style={styles.syncTitle}>
                {authSession
                  ? `☁️ ${displayName} (${providerLabel})`
                  : '☁️ 로그인하고 찜 · 이용권 동기화'}
              </Text>
              <Text style={styles.syncSub}>
                {authSession
                  ? isSyncing
                    ? '클라우드와 관심 매물을 동기화하는 중...'
                    : `${entLabel} · 폰과 PC에서 자동 연동돼요.`
                  : cloudAvailable
                  ? '카카오·Apple 로그인 한 번으로 찜 목록과 이용권을 자동 동기화해요.'
                  : '지금은 기기 저장 모드로 동작 중이며, 아래 동기화 코드로 1초 이동이 가능해요.'}
              </Text>
            </View>
          </View>

          {!authSession && (
            <View style={styles.socialLoginGroup}>
              <View style={styles.socialBtnRow}>
                <TouchableOpacity
                  style={styles.kakaoBtn}
                  onPress={() => handleSocialLogin('kakao')}
                  activeOpacity={0.85}
                >
                  <Text style={styles.kakaoBtnText}>💬 카카오로 1초 로그인</Text>
                </TouchableOpacity>
                <TouchableOpacity
                  style={styles.appleBtn}
                  onPress={() => handleSocialLogin('apple')}
                  activeOpacity={0.85}
                >
                  <Text style={styles.appleBtnText}> Apple로 계속하기</Text>
                </TouchableOpacity>
              </View>
              {!!socialNotice && <Text style={styles.socialNoticeText}>{socialNotice}</Text>}
              {cloudAvailable && (
                <TouchableOpacity
                  onPress={() => {
                    setAuthMessage('');
                    setAuthModalVisible(true);
                  }}
                  activeOpacity={0.7}
                  style={styles.emailFallbackLink}
                >
                  <Text style={styles.emailFallbackLinkText}>이메일로 계속하기 (보조)</Text>
                </TouchableOpacity>
              )}
            </View>
          )}

          <View style={styles.syncActionsRow}>
            {authSession && (
              <>
                <TouchableOpacity
                  style={styles.syncPrimaryBtn}
                  onPress={syncNow}
                  disabled={isSyncing}
                  activeOpacity={0.85}
                >
                  <Text style={styles.syncPrimaryBtnText}>
                    {isSyncing ? '동기화 중...' : '지금 동기화'}
                  </Text>
                </TouchableOpacity>
                <TouchableOpacity
                  style={styles.syncSecondaryBtn}
                  onPress={signOutAccount}
                  activeOpacity={0.85}
                >
                  <Text style={styles.syncSecondaryBtnText}>로그아웃</Text>
                </TouchableOpacity>
              </>
            )}
            <TouchableOpacity
              style={styles.syncSecondaryBtn}
              onPress={() => {
                setSyncFeedback('');
                setSyncModalVisible(true);
              }}
              activeOpacity={0.85}
            >
              <Text style={styles.syncSecondaryBtnText}>📋 코드 백업 · 복원</Text>
            </TouchableOpacity>
          </View>
        </View>

        {favorites.length > 0 && (
          <Text style={styles.headerCount}>
            총 <Text style={{ color: '#2563eb', fontWeight: '800' }}>{favorites.length}건</Text>의 찜한 매물
          </Text>
        )}
      </View>
    );
  };

  const renderItem = ({ item }: { item: FeedItem }) => {
    const sourceMeta = getSourceBadgeMeta(item);
    const lease = isOnbidLease(item);
    const saleChip = formatSaleDateChip(item, { includeTime: false });

    return (
      <TouchableOpacity
        style={styles.card}
        activeOpacity={0.9}
        onPress={() => {
          markAppNavigation();
          router.push(`/detail/${encodeURIComponent(item.case_number)}`);
        }}
      >
        <Image source={{ uri: item.photo_url }} style={styles.thumb} resizeMode="cover" />

        <View style={styles.infoBox}>
          <View style={styles.topRow}>
            <View style={{ flexDirection: 'row', alignItems: 'center', gap: 5, flexShrink: 1 }}>
              <View
                style={[
                  styles.badge,
                  { backgroundColor: sourceMeta.bg, borderWidth: 1, borderColor: sourceMeta.border },
                ]}
              >
                <Text style={[styles.badgeText, { color: sourceMeta.text }]}>{sourceMeta.label}</Text>
              </View>
              {!lease && (
                <View
                  style={[
                    styles.badge,
                    item.safety_grade === 'GREEN'
                      ? styles.badgeGreen
                      : item.safety_grade === 'YELLOW'
                      ? styles.badgeYellow
                      : styles.badgeRed,
                  ]}
                >
                  <Text style={styles.badgeText}>
                    {item.safety_grade === 'GREEN' ? '🟢 초급' : item.safety_grade === 'YELLOW' ? '🟡 중급' : '🔴 고수'}
                  </Text>
                </View>
              )}
            </View>
            <Text style={styles.dDay} numberOfLines={1}>
              {saleChip.label}
            </Text>
          </View>

          <Text style={styles.headline} numberOfLines={1}>
            {item.headline}
          </Text>

          <View style={styles.priceRow}>
            {lease ? (
              <>
                <Text style={styles.price}>연 {item.onbid_info?.annual_fee_str || item.min_bid_str}</Text>
                {item.onbid_info?.est_monthly_fee_str ? (
                  <Text style={[styles.gap, { color: '#047857' }]}>
                    (월 약 {item.onbid_info.est_monthly_fee_str})
                  </Text>
                ) : undefined}
              </>
            ) : (
              <>
                <Text style={styles.price}>{item.min_bid_str}</Text>
                {item.gap_amount > 0 ? (
                  <Text style={styles.gap}>({item.gap_amount_str} 저렴)</Text>
                ) : undefined}
              </>
            )}
          </View>

          <Text style={styles.loc} numberOfLines={1}>
            {item.location}
          </Text>
        </View>

        <TouchableOpacity
          style={styles.delBtn}
          onPress={() => toggleFavorite(item)}
          hitSlop={{ top: 10, bottom: 10, left: 10, right: 10 }}
        >
          <Text style={{ fontSize: 18 }}>✕</Text>
        </TouchableOpacity>
      </TouchableOpacity>
    );
  };

  return (
    <SafeAreaView style={styles.container}>
      <FlatList
        data={favorites}
        keyExtractor={(item) => item.case_number}
        renderItem={renderItem}
        contentContainerStyle={styles.listContent}
        showsVerticalScrollIndicator={false}
        ListHeaderComponent={renderSyncHeader}
        ListEmptyComponent={
          <View style={styles.emptyBox}>
            <Text style={{ fontSize: 48, marginBottom: 16 }}>⭐</Text>
            <Text style={styles.emptyTitle}>아직 찜한 매물이 없습니다</Text>
            <Text style={styles.emptySub}>
              ‘경매 떠먹기’ 화면에서 마음에 드는 매물에 별표(☆)를 눌러보세요.
            </Text>
          </View>
        }
      />

      {/* 동기화 코드 백업 · 복원 모달 */}
      <Modal
        visible={syncModalVisible}
        transparent
        animationType="fade"
        onRequestClose={() => setSyncModalVisible(false)}
      >
        <Pressable style={styles.modalBackdrop} onPress={() => setSyncModalVisible(false)}>
          <Pressable style={styles.modalCard} onPress={(e) => e.stopPropagation()}>
            <View style={styles.modalHeaderRow}>
              <Text style={styles.modalTitle}>🔄 관심 매물 기기 간 동기화</Text>
              <TouchableOpacity onPress={() => setSyncModalVisible(false)} style={styles.modalCloseBtn}>
                <Text style={styles.modalCloseText}>✕</Text>
              </TouchableOpacity>
            </View>
            <Text style={styles.modalDesc}>
              현재 찜한 매물({favorites.length}건)을 코드로 복사해 다른 기기에서 붙여넣으면 목록이 합쳐집니다.
            </Text>
            <TouchableOpacity style={styles.modalPrimaryBtn} onPress={handleCopySyncCode} activeOpacity={0.85}>
              <Text style={styles.modalPrimaryBtnText}>📤 내 찜 목록 동기화 코드 복사</Text>
            </TouchableOpacity>

            <View style={styles.modalDivider} />

            <Text style={styles.modalSubLabel}>다른 기기에서 복사한 코드 불러오기</Text>
            <TextInput
              style={styles.modalInput}
              value={syncInput}
              onChangeText={setSyncInput}
              placeholder="EBFAV1:2025타경104525,2025타경478"
              placeholderTextColor="#94a3b8"
              autoCapitalize="none"
              autoCorrect={false}
            />
            <TouchableOpacity style={styles.modalImportBtn} onPress={handleImportSyncCode} activeOpacity={0.85}>
              <Text style={styles.modalImportBtnText}>📥 코드 불러오기 (기존 찜과 병합)</Text>
            </TouchableOpacity>

            {!!syncFeedback && <Text style={styles.modalFeedback}>{syncFeedback}</Text>}
          </Pressable>
        </Pressable>
      </Modal>

      {/* Supabase 이메일 OTP 로그인 모달 */}
      <Modal
        visible={authModalVisible}
        transparent
        animationType="fade"
        onRequestClose={() => setAuthModalVisible(false)}
      >
        <Pressable style={styles.modalBackdrop} onPress={() => setAuthModalVisible(false)}>
          <Pressable style={styles.modalCard} onPress={(e) => e.stopPropagation()}>
            <View style={styles.modalHeaderRow}>
              <Text style={styles.modalTitle}>☁️ 이메일로 간편 로그인</Text>
              <TouchableOpacity onPress={() => setAuthModalVisible(false)} style={styles.modalCloseBtn}>
                <Text style={styles.modalCloseText}>✕</Text>
              </TouchableOpacity>
            </View>
            <Text style={styles.modalDesc}>
              비밀번호 없이 이메일 인증번호(6자리)만으로 폰·PC 관심 매물을 실시간 동기화합니다.
            </Text>
            <TextInput
              style={styles.modalInput}
              value={authEmail}
              onChangeText={setAuthEmail}
              placeholder="name@example.com"
              placeholderTextColor="#94a3b8"
              keyboardType="email-address"
              autoCapitalize="none"
              autoCorrect={false}
            />
            {otpSent && (
              <TextInput
                style={styles.modalInput}
                value={authOtp}
                onChangeText={setAuthOtp}
                placeholder="6자리 인증번호 입력"
                placeholderTextColor="#94a3b8"
                keyboardType="number-pad"
              />
            )}
            <TouchableOpacity
              style={styles.modalPrimaryBtn}
              onPress={otpSent ? handleVerifyOtp : handleSendOtp}
              disabled={authBusy}
              activeOpacity={0.85}
            >
              {authBusy ? (
                <ActivityIndicator color="#ffffff" size="small" />
              ) : (
                <Text style={styles.modalPrimaryBtnText}>
                  {otpSent ? '인증 완료하고 동기화 시작' : '인증번호 받기'}
                </Text>
              )}
            </TouchableOpacity>
            {!!authMessage && <Text style={styles.modalFeedback}>{authMessage}</Text>}
          </Pressable>
        </Pressable>
      </Modal>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  container: {
    flex: 1,
    backgroundColor: '#f8fafc',
  },
  listContent: {
    padding: 16,
    gap: 12,
  },
  headerBlock: {
    gap: 10,
    marginBottom: 4,
  },
  syncCard: {
    backgroundColor: '#ffffff',
    borderRadius: 16,
    padding: 14,
    borderWidth: 1,
    borderColor: '#e2e8f0',
    gap: 10,
  },
  syncTopRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  syncTitle: {
    fontSize: 14,
    fontWeight: '800',
    color: '#0f172a',
  },
  syncSub: {
    fontSize: 12,
    color: '#64748b',
    marginTop: 2,
    lineHeight: 17,
  },
  syncActionsRow: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 8,
  },
  socialLoginGroup: {
    gap: 8,
  },
  socialBtnRow: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 8,
  },
  kakaoBtn: {
    flex: 1,
    minWidth: 145,
    backgroundColor: '#FEE500',
    paddingHorizontal: 12,
    paddingVertical: 10,
    borderRadius: 10,
    alignItems: 'center',
    justifyContent: 'center',
  },
  kakaoBtnText: {
    color: '#191919',
    fontSize: 12.5,
    fontWeight: '800',
  },
  appleBtn: {
    flex: 1,
    minWidth: 145,
    backgroundColor: '#000000',
    paddingHorizontal: 12,
    paddingVertical: 10,
    borderRadius: 10,
    alignItems: 'center',
    justifyContent: 'center',
  },
  appleBtnText: {
    color: '#ffffff',
    fontSize: 12.5,
    fontWeight: '800',
  },
  socialNoticeText: {
    fontSize: 12,
    fontWeight: '700',
    color: '#b45309',
    backgroundColor: '#fffbeb',
    borderWidth: 1,
    borderColor: '#fde68a',
    borderRadius: 8,
    paddingHorizontal: 10,
    paddingVertical: 6,
  },
  emailFallbackLink: {
    alignSelf: 'flex-start',
    paddingVertical: 2,
  },
  emailFallbackLinkText: {
    fontSize: 12,
    color: '#64748b',
    textDecorationLine: 'underline',
    fontWeight: '600',
  },
  syncPrimaryBtn: {
    backgroundColor: '#1C1917',
    paddingHorizontal: 13,
    paddingVertical: 8,
    borderRadius: 10,
  },
  syncPrimaryBtnText: {
    color: '#ffffff',
    fontSize: 12.5,
    fontWeight: '800',
  },
  syncSecondaryBtn: {
    backgroundColor: '#f1f5f9',
    borderWidth: 1,
    borderColor: '#cbd5e1',
    paddingHorizontal: 12,
    paddingVertical: 8,
    borderRadius: 10,
  },
  syncSecondaryBtnText: {
    color: '#1e293b',
    fontSize: 12.5,
    fontWeight: '700',
  },
  headerCount: {
    fontSize: 14,
    color: '#64748b',
    fontWeight: '600',
  },
  card: {
    flexDirection: 'row',
    backgroundColor: '#ffffff',
    borderRadius: 16,
    padding: 12,
    borderWidth: 1,
    borderColor: '#e2e8f0',
    alignItems: 'center',
    gap: 12,
  },
  thumb: {
    width: 80,
    height: 80,
    borderRadius: 12,
    backgroundColor: '#cbd5e1',
  },
  infoBox: {
    flex: 1,
    gap: 4,
  },
  topRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 6,
  },
  badge: {
    paddingHorizontal: 6,
    paddingVertical: 2,
    borderRadius: 6,
  },
  badgeGreen: {
    backgroundColor: '#ecfdf5',
  },
  badgeYellow: {
    backgroundColor: '#fefce8',
  },
  badgeRed: {
    backgroundColor: '#fef2f2',
  },
  badgeText: {
    fontSize: 10,
    fontWeight: '700',
  },
  dDay: {
    fontSize: 11,
    fontWeight: '800',
    color: '#1e3a8a',
    flexShrink: 1,
  },
  headline: {
    fontSize: 14,
    fontWeight: '800',
    color: '#0f172a',
  },
  priceRow: {
    flexDirection: 'row',
    alignItems: 'baseline',
    gap: 6,
  },
  price: {
    fontSize: 16,
    fontWeight: '900',
    color: '#1d4ed8',
  },
  gap: {
    fontSize: 11,
    color: '#16a34a',
    fontWeight: '600',
  },
  loc: {
    fontSize: 11,
    color: '#94a3b8',
  },
  delBtn: {
    padding: 6,
  },
  emptyBox: {
    paddingVertical: 72,
    alignItems: 'center',
    paddingHorizontal: 32,
  },
  emptyTitle: {
    fontSize: 17,
    fontWeight: '800',
    color: '#1e293b',
    marginBottom: 8,
  },
  emptySub: {
    fontSize: 13,
    color: '#64748b',
    textAlign: 'center',
    lineHeight: 20,
  },
  modalBackdrop: {
    flex: 1,
    backgroundColor: 'rgba(15, 23, 42, 0.55)',
    justifyContent: 'center',
    alignItems: 'center',
    padding: 20,
  },
  modalCard: {
    width: '100%',
    maxWidth: 400,
    backgroundColor: '#ffffff',
    borderRadius: 20,
    padding: 20,
    gap: 10,
  },
  modalHeaderRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
  },
  modalTitle: {
    fontSize: 16.5,
    fontWeight: '900',
    color: '#0f172a',
  },
  modalCloseBtn: {
    width: 30,
    height: 30,
    borderRadius: 15,
    backgroundColor: '#f1f5f9',
    alignItems: 'center',
    justifyContent: 'center',
  },
  modalCloseText: {
    fontSize: 13,
    fontWeight: '700',
    color: '#475569',
  },
  modalDesc: {
    fontSize: 12.5,
    color: '#475569',
    lineHeight: 18,
  },
  modalSubLabel: {
    fontSize: 12,
    fontWeight: '700',
    color: '#334155',
  },
  modalDivider: {
    height: 1,
    backgroundColor: '#e2e8f0',
    marginVertical: 4,
  },
  modalInput: {
    borderWidth: 1.5,
    borderColor: '#cbd5e1',
    borderRadius: 12,
    paddingHorizontal: 12,
    paddingVertical: 10,
    fontSize: 13.5,
    color: '#0f172a',
    backgroundColor: '#f8fafc',
  },
  modalPrimaryBtn: {
    backgroundColor: '#1C1917',
    borderRadius: 12,
    paddingVertical: 12,
    alignItems: 'center',
  },
  modalPrimaryBtnText: {
    color: '#ffffff',
    fontSize: 13.5,
    fontWeight: '800',
  },
  modalImportBtn: {
    backgroundColor: '#2563eb',
    borderRadius: 12,
    paddingVertical: 12,
    alignItems: 'center',
  },
  modalImportBtnText: {
    color: '#ffffff',
    fontSize: 13.5,
    fontWeight: '800',
  },
  modalFeedback: {
    fontSize: 12.5,
    fontWeight: '700',
    color: '#047857',
    lineHeight: 18,
  },
});
