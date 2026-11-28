import React, { createContext, useContext, useEffect, useState } from 'react';
import { FeedItem, MobileFeedData } from '../types/feed';
import { fetchFullFeedIndex, getSeedFeedData } from '../utils/feedLoader';

interface FeedContextValue {
  feedData: MobileFeedData;
  items: FeedItem[];
  isLoadingFull: boolean;
  isFullLoaded: boolean;
}

const seed = getSeedFeedData();

const FeedContext = createContext<FeedContextValue>({
  feedData: seed,
  items: seed.items || [],
  isLoadingFull: false,
  isFullLoaded: false,
});

export function FeedProvider({ children }: { children: React.ReactNode }) {
  const [feedData, setFeedData] = useState<MobileFeedData>(seed);
  const [isLoadingFull, setIsLoadingFull] = useState(true);
  const [isFullLoaded, setIsFullLoaded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    fetchFullFeedIndex()
      .then((loaded) => {
        if (!cancelled && loaded && Array.isArray(loaded.items) && loaded.items.length > 0) {
          setFeedData(loaded);
          setIsFullLoaded(true);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setIsLoadingFull(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <FeedContext.Provider
      value={{
        feedData,
        items: feedData.items || [],
        isLoadingFull,
        isFullLoaded,
      }}
    >
      {children}
    </FeedContext.Provider>
  );
}

export function useFeed() {
  return useContext(FeedContext);
}
