const AppState = {
    currentFolderId: null,
    currentViewRequestId: null, 
    folderTreeData: [],
    folderMap: new Map(),
    currentFolderContents: { folders: [], files: [] },
    selectedItems: [],
    lastSelectedAnchorKey: null,
    navHistory: [],
    navHistoryIndex: -1,
    sidebarCollapsed: false,
    onboardingCompleted: false,
    currentSort: { key: 'name', order: 'asc' },
    isSearching: false,
    searchTerm: '',
    searchScope: 'all',
    userInfo: null,
    userAvatar: null,
    currentPage: 'files',
    viewMode: 'list', // 'list' or 'grid'
    viewModeScope: 'per_path', // 'per_path' or 'global'
    globalViewMode: 'list',
    folderViewModes: {},
    accountScope: 'default',
    currentThumbnails: {}, // Cache for current folder thumbnails
    currentThumbnailsFolderId: null,
    
    trashItems: [],
    trashSort: { key: 'trashed_date', order: 'desc' },

    isDragging: false,
    draggedItems: [],
    dragHoverTimer: null,
};
